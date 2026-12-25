"""Custom design rules (``.kicad_dru``): reading, the managed pair-clearance block, a condition
evaluator and a KiCad load probe (GitHub issue 131; docs/ARCHITECTURE.md "Custom rules").

What KiCad 10.0.7 does with the file (measured with ``kicad-cli pcb drc`` on scratch copies):

* **One error drops the whole file, silently.** A missing ``(version 1)``, an unbalanced
  parenthesis, an unknown constraint name, an unparsable condition, an unknown function in a
  condition or a number without a unit (``(min 0.5)``; write ``0.5mm``) makes ``kicad-cli`` ignore
  EVERY rule of the file: exit code 0, no message, the report simply lacks the rule's violations.
  ``load_probe`` is the only authoritative check that a file loads.
* **A length is read only as KiCad was measured to read it** (10.0.9, issue 571): digits, an optional
  fraction, then ``mm``, ``mil`` or ``in`` in lower case, with nothing or plain spaces between. KiCad drops the
  file for ``um``, ``MM``, ``.5mm`` or a tab before the unit, and computes ``5mm + 1mm``, ``(5mm)`` and
  ``"5mm"``, which this module names and does not work out. ``parse`` accepts only measured forms.
* A clearance rule **replaces** the net class clearance and the board minimum for the items it
  matches, in either direction: a rule of 0.1 mm lets 0.25 mm gaps pass where the class asks for
  0.8 mm (a loosening). Of several matching rules the LAST in the file wins.
* ``A.NetClass == 'x'`` is true when ``x`` is any constituent class of the item's net or its whole
  effective name (``'X,HV'``); ``'HV,X'`` (a different order) is false. ``NetClass`` and ``NetName`` compare
  case-INsensitively in ``==`` (``'hv'`` matches ``HV``), ``hasNetclass`` case-sensitively; ``*`` and ``?`` in the
  compared text are wildcards; ``(min 0.9 mm)`` with a space before the unit is accepted. The rule matches with A and B
  in either order. ``A.hasNetclass('x')`` and ``A.NetName == 'n'`` match the same way.
* Without a rule, two nets are held apart by the largest of the two net classes' clearances and the
  board minimum.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import write_layer

DRU_SUFFIX = ".kicad_dru"


class Unread(str):
    """A problem of ``parse`` that does not mean that KiCad drops the file: the rule's structure is read, but one
    of its values, words or conditions is not one this module knows. A plain problem is a defect KiCad drops the
    whole file for, as measured, unless an ``Obscured`` one stands beside it: then the text was not split into
    words as KiCad splits it, and the plain ones can be a consequence of that. ``in_condition``: only the text of a
    condition is not read; the rule, its values and its layer are."""

    in_condition = False


class Obscured(Unread):
    """KiCad may load the file and see other rules than the ones read here."""


# --- tokenizer ---------------------------------------------------------------------

_LEXED_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")  # no name for KiCad (measured)
_BLANKS = " \t\r\n"  # measured: any other blank character is part of a word for KiCad


class Str(str):
    """A quoted string token (a rule name or condition), as opposed to a bare atom."""


def tokenize_checked(text: str) -> tuple[list[Any], list[str]]:
    """Parse ``.kicad_dru`` text into nested lists: ``#`` comments, double-quoted strings with
    backslash escapes, bare atoms. Unbalanced input is closed at end of file and reported in the
    second result (KiCad drops a file with such a defect, but for the ``Obscured`` ones)."""
    problems: list[str] = []
    if "${" in text or "@{" in text:
        problems.append(Obscured("a text variable or expression (${..} or @{..}), which KiCad fills in before it reads the rules"))
    if "\0" in text:
        problems.append(Obscured("a NUL character: KiCad skips the rest of its line"))
        text = re.sub(r"\0[^\n]*", "", text)
    number: tuple[int, str] | None = None  # the last token and where it ended, when it was a number
    root: list[Any] = []
    stack: list[list[Any]] = [root]
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        if char.isspace():
            if char not in _BLANKS:
                problems.append(f"a blank character {char!r} outside a string: KiCad takes only space, tab and line ends")
            i += 1
        elif char == "#":
            if text[text.rfind("\n", 0, i) + 1 : i].strip():  # measured: only a comment that starts its line is one
                problems.append(Obscured("a # after other text on its line, which KiCad does not take as a comment"))
            while i < n and text[i] not in "\r\n":
                i += 1
            if text[i : i + 1] == "\r" and text[i + 1 : i + 2] != "\n":
                problems.append(Obscured("a comment that ends in a lone carriage return: for KiCad it runs on to the next line feed"))
        elif char == "(":
            number = None
            child: list[Any] = []
            stack[-1].append(child)
            stack.append(child)
            i += 1
        elif char == ")":
            number = None
            if len(stack) > 1:
                stack.pop()
            else:
                problems.append("a closing parenthesis without an opening one")
            i += 1
        elif char == '"':
            number = None
            if i and text[i - 1] not in _BLANKS + '()"':
                problems.append(Obscured("a quote inside a word"))
            i += 1
            chars: list[str] = []
            while i < n and text[i] != '"':
                if text[i] == "\n":
                    problems.append("a string over more than one line: KiCad ignores the whole file")
                if text[i] == "\\" and i + 1 < n:
                    i += 1
                    if text[i] not in '"\\':
                        problems.append(Unread(f"an escape in a string that is not read: \\{text[i]}"))
                        chars.append("\\")  # kept, so that nobody takes the rest for the text KiCad sees
                chars.append(text[i])
                i += 1
            if i >= n:
                problems.append("a string that is never closed")
            i += 1  # closing quote (or end of file)
            stack[-1].append(Str("".join(chars)))
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in '()"#':
                i += 1
            word = text[start:i]
            if number is not None and text[number[0] : start].strip(" "):
                problems.append(f"more than spaces between {number[1]} and {word}: KiCad ignores the whole file")
            if "|" in word:
                problems.append(f"a | outside a string: {word}")
            number = (i, word) if _LEXED_NUMBER.fullmatch(word) else None
            stack[-1].append(word)
    if len(stack) > 1:
        problems.append(f"{len(stack) - 1} opening parenthesis(es) never closed")
    return root, problems


def tokenize(text: str) -> list[Any]:
    return tokenize_checked(text)[0]


def atom(node: Any) -> str | None:
    return node.lower() if isinstance(node, str) and not isinstance(node, Str) else None


def render(node: Any) -> str:
    if isinstance(node, list):
        return "(" + " ".join(render(c) for c in node) + ")"
    if isinstance(node, Str):
        escaped = node.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return str(node)


def constraints_in(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, list):
        if node and atom(node[0]) == "constraint" and len(node) > 1:
            kind = atom(node[1])
            if kind:
                found.append(kind)
        for child in node:
            found.extend(constraints_in(child))
    return found


# --- the rule model ------------------------------------------------------------------

_LENGTH = re.compile(r"(-?[0-9]+(?:\.[0-9]+)?)(mm|mil|in)")
_PLAIN = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_UNIT_MM = {"mm": 1.0, "in": 25.4, "mil": 0.0254}
_MAX_MM = 2147.0  # KiCad holds lengths as 32-bit nanometres: 3000mm is 2147.4836 mm (measured)


@dataclass(frozen=True)
class Constraint:
    kind: str
    min_mm: float | None = None
    max_mm: float | None = None
    opt_mm: float | None = None
    unread: bool = False  # one of its min, max and opt is not read: that value is None, not absent


@dataclass(frozen=True)
class Rule:
    name: str
    condition: str | None
    constraints: tuple[Constraint, ...]
    layer: str | None
    severity: str | None
    text: str
    order: int  # position among the file's rules, from 0
    managed: bool = False

    def clearance(self) -> Constraint | None:
        return next((c for c in self.constraints if c.kind == "clearance"), None)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "condition": self.condition,
            "constraints": [
                {
                    "kind": c.kind,
                    **{k: v for k, v in (("min_mm", c.min_mm), ("max_mm", c.max_mm), ("opt_mm", c.opt_mm)) if v is not None},
                    **({"value_not_read": True} if c.unread else {}),
                }
                for c in self.constraints
            ],
            "layer": self.layer,
            "severity": self.severity,
            "managed_by_boardproof": self.managed,
            "order": self.order,
            "text": self.text,
        }


def _bare(node: Any) -> bool:
    return isinstance(node, str) and not isinstance(node, Str)


def _length(args: list) -> float | None:
    """The millimetres of a length written as KiCad is known to read it (``0.5mm``, ``0.5 mm``), else None."""
    if not all(map(_bare, args)) or not (len(args) == 1 or (len(args) == 2 and args[1] in _UNIT_MM)):
        return None
    match = _LENGTH.fullmatch("".join(args))
    value = float(match[1]) * _UNIT_MM[match[2]] if match else None
    return value if value is not None and abs(value) <= _MAX_MM else None


_COUNT_TYPES = frozenset(("via_count", "via_dangling", "track_angle", "bridged_mask"))  # measured: a bare number, no unit


def _value(kind: str, args: list) -> float | None:
    if kind in _COUNT_TYPES:
        return float(args[0]) if len(args) == 1 and _bare(args[0]) and _PLAIN.fullmatch(args[0]) else None
    return None if kind == "solder_paste_rel_margin" else _length(args)


def _is_limit(part: Any) -> bool:
    return isinstance(part, list) and bool(part) and _bare(part[0]) and part[0] in ("min", "max", "opt")


def _constraint(node: list) -> Constraint | None:
    kind = atom(node[1]) if len(node) > 1 else None
    if not kind:
        return None
    values = {part[0]: _value(kind, part[1:]) for part in node[2:] if _is_limit(part)}  # measured: the last one counts
    return Constraint(kind, values.get("min"), values.get("max"), values.get("opt"), None in values.values())


# Measured on kicad-cli 10.0.9: what a rule and a constraint may hold. priority and comments are refused in a rule.
_RULE_ITEMS = ("constraint", "condition", "layer", "severity")
PHYSICAL_CLEARANCE = "physical_clearance"
# Measured (issue 671): KiCad reads the second name as the first. Of the matching rules of either name the last wins, and with
# both in one rule it ignores the whole file. Only this place pairs them: other modules use ``same_constraint`` or ``PHYSICAL_KINDS``.
_OTHER_NAME = {"mechanical_clearance": PHYSICAL_CLEARANCE, "mechanical_hole_clearance": "physical_hole_clearance"}
PHYSICAL_KINDS = (*_OTHER_NAME.values(), *_OTHER_NAME)


def same_constraint(kind: str | None) -> str | None:
    """The one name to compare ``kind`` under: two kinds are one constraint for KiCad exactly when this is equal."""
    return _OTHER_NAME.get(kind or "", kind)


_LENGTH_TYPES = frozenset(
    "clearance creepage hole_clearance hole_to_hole edge_clearance courtyard_clearance silk_clearance "
    "track_width annular_width via_diameter hole_size text_height text_thickness thermal_relief_gap thermal_spoke_width connection_width "
    "solder_mask_expansion solder_mask_sliver solder_paste_abs_margin diff_pair_gap diff_pair_uncoupled length "
    "track_segment_length skew".split()
) | frozenset(PHYSICAL_KINDS)
_LIMIT_TYPES = _LENGTH_TYPES | _COUNT_TYPES | {"solder_paste_rel_margin"}  # the last: a ratio, whose number is never read
_WORDS = {
    "disallow": frozenset("track via through_via micro_via buried_via blind_via pad zone text graphic hole footprint".split()),
    "zone_connection": frozenset(("solid", "thermal_reliefs", "none")),
}
_SEVERITIES = ("ignore", "warning", "error", "exclusion")


def _constraint_problem(node: list) -> str | None:
    """Why the constraint cannot be called read, or None."""
    text = render(node)[:80]
    args = node[1:]
    if not args or not _bare(args[0]) or _LEXED_NUMBER.fullmatch(args[0]):
        return f"a malformed constraint: {text}"
    kind, items = args[0], args[1:]
    if kind in _WORDS:
        if any(isinstance(x, list) for x in items) or (kind == "zone_connection" and len(items) != 1):
            return f"a malformed constraint: {text}"
        unknown = [x for x in items if x not in _WORDS[kind]]
        return Unread(f"a word of {kind} that is not known: {unknown[0]}") if unknown else None
    if kind == "min_resolved_spokes":
        if len(items) != 1 or not _bare(items[0]):
            return f"a malformed constraint: {text}"
        return None if re.fullmatch(r"-?[0-9]+", items[0]) else Unread(f"a number that is not read: {text}")
    if kind == "assertion":  # KiCad loads a file with a broken assertion: its expression is not judged here
        bad = len(items) != 1 or isinstance(items[0], list) or (_bare(items[0]) and _LEXED_NUMBER.fullmatch(items[0]))
        return f"a malformed constraint: {text}" if bad else None
    if kind not in _LIMIT_TYPES:
        return Unread(f"a constraint type that is not known (KiCad ignores a file with one it does not know): {text}")
    for item in items:
        if not _is_limit(item) and not (kind == "skew" and item == ["within_diff_pairs"]):
            return f"a malformed constraint: {text}"
        if _is_limit(item) and _value(kind, item[1:]) is None:
            if kind in _LENGTH_TYPES and len(item) == 2 and _bare(item[1]) and re.fullmatch(r"[0-9]+(\.[0-9]+)?", item[1]):
                return f"a length without a unit (write 0.5mm, not 0.5): {text}"
            wanted = "a plain number" if kind in _COUNT_TYPES else "a plain length such as 0.5mm, 0.5 mm, 20mil or 0.1in"
            return Unread(f"a value that is not read, because it is not {wanted}: {text}")
    return None


_LAYERS = (
    "F.Cu", "B.Cu", *(f"In{n}.Cu" for n in range(1, 31)), "Edge.Cuts", "Margin", "Rescue",
    *(f"{side}.{name}" for side in "FB" for name in ("Mask", "Paste", "Adhes", "Adhesive", "SilkS", "Silkscreen", "Fab", "CrtYd", "Courtyard")),
    "Dwgs.User", "User.Drawings", "Cmts.User", "User.Comments", "Eco1.User", "User.Eco1", "Eco2.User", "User.Eco2",
    *(f"User.{n}" for n in range(1, 46)),
)


def _known_layer(name: str) -> bool:
    """A layer name of KiCad, or a pattern with ``*`` or ``?`` that one of them fits."""
    pattern = re.escape(name).replace(r"\*", ".*").replace(r"\?", ".")
    return name in ("outer", "inner") or any(re.fullmatch(pattern, layer) for layer in _LAYERS)


def _shape_problems(tree: list[Any]) -> list[str]:
    """The shapes KiCad 10 refuses as a whole that the model above would read past (each probed with
    ``load_probe``, issue 251): keywords are lower case only; top level holds ``(version N)`` and
    ``(rule ...)`` and nothing else; a rule holds a name and then only constraint, condition, layer and
    severity items of the arity below."""
    found: list[str] = []
    for node in tree:
        if not isinstance(node, list) or not node or not _bare(node[0]):
            found.append(f"an item that is neither (version N) nor (rule ...): {render(node)[:60]}")
        elif node[0] == "version":
            if len(node) != 2 or not _bare(node[1]):
                found.append(f"a malformed version line: {render(node)}")
        elif node[0] != "rule":
            found.append(f"an unknown top-level item (only version and rule, in lower case): {render(node)[:60]}")
        else:
            found.extend(_rule_shape_problems(node))
    return found


def _rule_shape_problems(rule: list[Any]) -> list[str]:
    name = render(rule[1]) if len(rule) > 1 else "?"
    if len(rule) > 1 and isinstance(rule[1], list):
        return []  # parse() reports a rule without a name
    seen: set[str] = set()
    kinds: dict[str | None, str | None] = {}
    found: list[str] = []
    if len(rule) > 1 and _bare(rule[1]) and _LEXED_NUMBER.fullmatch(rule[1]):
        found.append(f"rule {name}: a number as a name must be in quotes: KiCad ignores the whole file")
    for part in rule[2:]:
        head = part[0] if isinstance(part, list) and part else None
        args = part[1:] if head is not None else []
        if not _bare(head) or head not in _RULE_ITEMS:
            found.append(f"rule {name}: an item KiCad does not accept in a rule: {render(part)[:60]}")
        elif head == "constraint":
            if (problem := _constraint_problem(part)) is not None:
                found.append(type(problem)(f"rule {name}: {problem}"))
            kind = args[0] if args and _bare(args[0]) else None
            if kind is not None and (first := kinds.get(same_constraint(kind))) is not None:
                also = "" if first == kind else f" ({first} is another name of it)"
                found.append(f"rule {name}: two constraints of the type {kind}{also}: KiCad ignores the whole file")
            kinds[same_constraint(kind)] = kind
        elif head == "condition" and len(args) == 1 and _bare(args[0]):
            found.append(Unread(f"rule {name}: a condition that is not one quoted string: {render(part)[:60]}"))
        elif head == "condition" and not (len(args) == 1 and isinstance(args[0], Str)):
            found.append(f"rule {name}: a condition must be one quoted string: {render(part)[:60]}")
        elif head == "layer" and (len(args) != 1 or head in seen or isinstance(args[0], list) or (isinstance(args[0], Str) and args[0] in ("outer", "inner"))):
            found.append(f"rule {name}: a layer item must be one layer, once: {render(part)[:60]}")
        elif head == "severity" and not (len(args) == 1 and _bare(args[0]) and args[0] in _SEVERITIES):
            found.append(f"rule {name}: a severity must be ignore, warning, error or exclusion: {render(part)[:60]}")
        elif head == "layer" and not _known_layer(args[0]):
            found.append(Unread(f"rule {name}: a layer that is not known: {render(part)[:60]}"))
        elif head == "condition" and (why := condition_problem(args[0])) is not None:
            unread = Unread(f"rule {name}: a condition that is not read ({why}): {render(part)[:80]}")
            unread.in_condition = True
            found.append(unread)
        if head == "layer":
            seen.add(head)
    return found


def parse(text: str) -> tuple[list[Rule], int | None, list[str]]:
    """``(rules, version, problems)``. No problem means that every part of the file has a form KiCad 10.0.9 was
    measured to load and to read as given here; anything else is named (issue 571). A plain problem is a defect
    KiCad drops the whole file for (see ``Unread`` for the exception); an ``Unread`` one is a value, word or condition this module does not know,
    and an ``Obscured`` one can hide or change a rule. A length that is not read is None with ``unread`` set.
    Not judged: the expression of an ``assertion`` (KiCad loads a file with a broken one). ``load_probe`` decides
    whether KiCad loads the file."""
    tree, problems = tokenize_checked(text)
    problems.extend(_shape_problems(tree))
    version: int | None = None
    rules: list[Rule] = []
    managed_names = _managed_rule_names(text)
    for node in tree:
        if not isinstance(node, list) or not node:
            continue
        head = atom(node[0])
        if head == "version" and len(node) > 1:
            try:
                if not _LEXED_NUMBER.fullmatch(str(node[1])):  # float() also takes 1_0 and other scripts' digits
                    raise ValueError
                version = int(float(str(node[1])))  # measured: (version 1.5) loads
            except (ValueError, OverflowError):
                problems.append(f"the version line is not a number: {render(node)}")
        elif head == "rule":
            name = str(node[1]) if len(node) > 1 and not isinstance(node[1], list) else None
            if name is None:
                problems.append(f"a rule without a name: {render(node)[:80]}")
                name = "?"
            condition = layer = severity = None
            constraints: list[Constraint] = []
            for part in node[2:]:
                if not (isinstance(part, list) and part):
                    continue
                key = atom(part[0])
                if key == "version":
                    problems.append(f"rule {name!r}: a (version N) inside a rule: KiCad ignores the whole file")
                elif key == "condition" and len(part) > 1:
                    condition = str(part[1])
                elif key == "layer" and len(part) > 1:
                    layer = str(part[1])
                elif key == "severity" and len(part) > 1:
                    severity = str(part[1]).lower()
                elif key == "constraint":
                    parsed = _constraint(part)
                    if parsed is not None:
                        constraints.append(parsed)
            rules.append(
                Rule(name, condition, tuple(constraints), layer, severity, render(node), len(rules), name in managed_names)
            )
    # measured (kicad-cli 10): comments and blank lines may precede (version N); a rule or any other item may not
    first = tree[0] if tree else None
    if _bare(first):
        pass  # reported as the bare atom it is (a byte order mark is one)
    elif version is None or not (isinstance(first, list) and first and atom(first[0]) == "version"):
        problems.append("no (version N) line before the first rule: KiCad ignores a rules file without one")
    return rules, version, problems


# --- conditions -------------------------------------------------------------------------

# Measured on kicad-cli 10.0.9, one DRC per name: a name KiCad does not know drops the whole file. Case is ignored.
_FUNCTIONS = {  # name -> number of arguments
    **dict.fromkeys("isplated ismicrovia isblindvia isburiedvia isblindburiedvia iscoupleddiffpair".split(), 0),
    **dict.fromkeys(
        "existsonlayer insidecourtyard insidefrontcourtyard insidebackcourtyard insidearea intersectscourtyard "
        "intersectsfrontcourtyard intersectsbackcourtyard intersectsarea intersectskeepout enclosedbyarea memberof "
        "memberofgroup memberoffootprint memberofsheet memberofsheetorchildren indiffpair hasnetclass hasexactnetclass "
        "hascomponentclass getfield".split(), 1),
    "fromto": 2,
}
_PROPERTIES = frozenset(
    "type layer width netclass net_class netname net position_x position_y start_x start_y end_x end_y locked parent "
    "orientation reference pad_type pad_number pad_shape shape hole_size_x hole_size_y hole_shape hole diameter via_type "
    "layer_top layer_bottom size_x size_y pin_name pin_type fabrication_property clearance_override thermal_relief_gap "
    "thermal_relief_spoke_width thermal_relief_spoke_angle soldermask_margin_override solderpaste_margin_override "
    "solderpaste_margin_ratio_override corner_radius corner_radius_ratio pad_to_die_length pad_to_die_delay name clearance "
    "thickness mirrored text height bold italic visible keep_upright line_width line_style radius knockout component_class "
    "library_link library_description keywords do_not_populate exempt_from_courtyard_requirement "
    "exclude_from_bill_of_materials exclude_from_position_files not_in_schematic fill fill_mode hatch_gap hatch_width "
    "remove_islands soldermask front_tenting pad_connections minimum_width copper_layers zone_connection_style".split()
)
# KiCad drops a file whose condition holds about 100 open symbols at once: one per parenthesis and "!", two per waiting
# "&&" or "||" (measured: 96 levels of "(" load, 24 of "A.Locked && !(", 10 of "!!!!!!!!("). At most two operators wait
# in one level, so a level is counted as 5 and each "!" as 1.
_MAX_OPEN = 80
_READ_TOKEN = re.compile(
    r""" *(?:(?P<str>'[^'\\]*')|(?P<num>-?[0-9]+(?:\.[0-9]+)? *(?:mm|mil|in|deg)(?![\w.]))|(?P<op>==|!=|<=|>=|&&|\|\||[()!,<>])"""
    r"""|(?P<call>(?:AB|A|B)\.[A-Za-z_]+(?= *\())|(?P<prop>(?:[AB]\.[A-Za-z_]+|L|null)(?![\w.])))"""
)


class _ConditionReader:
    """Reads the conditions made of comparisons, functions, ``!``, ``&&``, ``||`` and parentheses, whose names and units
    are all measured. Arithmetic and everything else raises ``_Unsupported`` with the reason."""

    def __init__(self, text: str) -> None:
        self.tokens: list[tuple[str, str]] = []
        self.at = self.open = position = 0
        text = text.rstrip(" ")
        while position < len(text):
            match = _READ_TOKEN.match(text, position)
            if match is None:
                raise _Unsupported(f"at {text[position:].strip(' ')[:30]!r}")
            self.tokens.append((str(match.lastgroup), match[str(match.lastgroup)]))
            position = match.end()

    def next(self) -> tuple[str, str]:
        return self.tokens[self.at] if self.at < len(self.tokens) else ("end", "its end")

    def take(self, *values: str) -> bool:
        if self.next()[0] == "op" and self.next()[1] in values:
            self.at += 1
            return True
        return False

    def need(self, value: str) -> None:
        if not self.take(value):
            raise _Unsupported(f"{value!r} was expected at {self.next()[1]}")

    def read(self) -> None:
        self.either()
        if self.next()[0] != "end":
            raise _Unsupported(f"at {self.next()[1]}")

    def either(self) -> None:
        self.term()
        while self.take("&&", "||"):
            self.term()

    def term(self) -> None:
        negations = 0
        while self.take("!"):
            negations += 1
        nested = self.take("(")
        cost = negations + (5 if nested else 0)
        if self.open + cost > _MAX_OPEN:
            raise _Unsupported("nested too deep")
        if nested:
            self.open += cost
            self.either()
            self.need(")")
            self.open -= cost
            return
        kind, value = self.next()
        if kind == "call" and value.lower() != "a.getfield" and value.lower() != "b.getfield":
            self.call()
            return
        self.operand()
        if self.take("==", "!=", "<", ">", "<=", ">="):
            if negations:
                raise _Unsupported("KiCad applies ! to the left value of a comparison only")
            self.operand()
        elif kind != "prop":
            raise _Unsupported(f"a comparison was expected after {value}")

    def operand(self) -> None:
        kind, value = self.next()
        if kind == "call" and value.lower().endswith(".getfield"):
            self.call()
            return
        if kind not in ("str", "num", "prop"):
            raise _Unsupported(f"a value was expected at {value}")
        if kind == "prop" and "." in value and value[2:].lower() not in _PROPERTIES:
            raise _Unsupported(f"the property {value} is not known")
        self.at += 1

    def call(self) -> None:
        item, name = self.next()[1].split(".")
        count = _FUNCTIONS.get(name.lower())
        if count is None or (item == "AB" and name.lower() != "iscoupleddiffpair"):
            raise _Unsupported(f"the function {item}.{name} is not known")
        self.at += 1
        self.need("(")
        for index in range(count):
            if index:
                self.need(",")
            kind, value = self.next()
            if kind != "str" and not (name.lower() == "existsonlayer" and value.lower() in ("a.layer", "b.layer")):
                raise _Unsupported(f"{name} takes a name in single quotes")
            if value == "''" and name.lower() not in ("existsonlayer", "getfield"):  # measured: drops the file
                raise _Unsupported(f"{name} with an empty name")
            self.at += 1
        self.need(")")


def condition_problem(condition: str) -> str | None:
    """Why ``condition`` is not one KiCad is known to load as written, or None. Blank: it holds everywhere."""
    try:
        if condition.strip(" "):
            _ConditionReader(condition).read()
    except (_Unsupported, RecursionError) as exc:
        return str(exc) or "nested too deep"
    return None


@dataclass(frozen=True)
class ItemCtx:
    """What is known of one item beside its net, for ``cannot_match``: ``type`` as KiCad's ``A.Type`` names it
    (Track, also for an arc; Via; Pad; Zone). ``in_footprint``: a pad or a footprint's zone; its ``reference`` and
    ``library_link`` are None where they are not known."""

    type: str
    in_footprint: bool = False
    reference: str | None = None
    library_link: str | None = None


@dataclass(frozen=True)
class NetCtx:
    """What a condition can tell of one item: its net's name and constituent classes, and ``item`` when known."""

    name: str
    classes: tuple[str, ...]
    item: ItemCtx | None = None

    @property
    def effective(self) -> str:
        return ",".join(self.classes)


_COND_TOKEN = re.compile(
    r"""\s*(?:(?P<str>'(?:[^'\\]|\\.)*')|(?P<op>==|!=|&&|\|\||[()!,])|(?P<word>[A-Za-z_][A-Za-z_0-9.]*))"""
)


class _Unsupported(Exception):
    pass


def _cond_tokens(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    text = text.rstrip()
    while pos < len(text):
        match = _COND_TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise _Unsupported(text[pos:])
        kind = match.lastgroup
        out.append((kind, match.group(kind)))
        pos = match.end()
    return out


def _and(a: bool | None, b: bool | None) -> bool | None:
    if a is False or b is False:
        return False
    return None if a is None or b is None else True


def _or(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    return None if a is None or b is None else False


def _not(a: bool | None) -> bool | None:
    return None if a is None else not a


def _wild(value: str) -> bool:
    return "*" in value or "?" in value


class _Evaluator:
    """KiCad's own precedence (measured, issue 571): ``||`` binds tighter than ``&&``, and ``!`` applies to the left
    value of a comparison only, which is not modelled."""

    def __init__(self, tokens: list[tuple[str, str]], a: NetCtx, b: NetCtx) -> None:
        self.t, self.i, self.items = tokens, 0, {"A": a, "B": b}

    def peek(self) -> tuple[str, str] | tuple[None, None]:
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self) -> tuple[str, str]:
        tok = self.peek()
        if tok[0] is None:
            raise _Unsupported("unexpected end")
        self.i += 1
        return tok  # type: ignore[return-value]

    def expect(self, value: str) -> None:
        if self.take()[1] != value:
            raise _Unsupported(value)

    def parse(self) -> bool | None:
        result = self.and_()
        if self.peek()[0] is not None:
            raise _Unsupported("trailing tokens")
        return result

    def and_(self) -> bool | None:
        result = self.or_()
        while self.peek() == ("op", "&&"):
            self.take()
            result = _and(result, self.or_())
        return result

    def or_(self) -> bool | None:
        result = self.not_()
        while self.peek() == ("op", "||"):
            self.take()
            result = _or(result, self.not_())
        return result

    def not_(self) -> bool | None:
        if self.peek() == ("op", "!"):
            self.take()
            following = self.peek()
            result = _not(self.not_())
            whole = following[0] == "op" or str(following[1]).endswith(".hasNetclass")  # "(" or another "!", or a function
            return result if whole else None
        return self.atom_()

    def string(self) -> str:
        kind, value = self.take()
        if kind != "str":
            raise _Unsupported("a quoted string was expected")
        return value[1:-1]

    def atom_(self) -> bool | None:
        kind, value = self.take()
        if (kind, value) == ("op", "("):
            result = self.and_()
            self.expect(")")
            return result
        if kind != "word":
            raise _Unsupported(value)
        item, _, member = value.partition(".")
        if item not in self.items or not member:
            self._skip_operand()
            return None  # a function or a property this evaluator does not model
        net = self.items[item]
        if net.item is not None:
            known = self._of_item(net.item, member.lower())
            if known is not None:
                return known[0]
        if member == "hasNetclass":
            self.expect("(")
            wanted = self.string()
            self.expect(")")
            return None if _wild(wanted) else wanted in net.classes
        if member in ("NetClass", "NetName"):
            op = self.take()
            if op[1] not in ("==", "!="):
                raise _Unsupported(op[1])
            wanted = self.string()
            if _wild(wanted):
                return None
            # KiCad compares NetClass and NetName case-INsensitively in == (measured 10.0.7); hasNetclass is not
            lowered = wanted.lower()
            have = (
                lowered in {c.lower() for c in net.classes} or lowered == net.effective.lower()
                if member == "NetClass"
                else lowered == net.name.lower()
            )
            return have if op[1] == "==" else not have
        self._skip_operand()
        return None

    def _of_item(self, item: ItemCtx, member: str) -> tuple[bool | None] | None:
        """The atom about ``A.Type``, ``A.Reference``, ``A.Library_Link`` or ``A.memberOfFootprint`` as a one-tuple of
        its value, or None when the atom is about something else (nothing is consumed then)."""
        rest = self.t[self.i:self.i + 3]
        if member == "memberoffootprint":  # measured (kicad-cli 10.0.9): holds for no track, arc, via or board zone
            if item.in_footprint or [k for k, _v in rest] != ["op", "str", "op"] or (rest[0][1], rest[2][1]) != ("(", ")"):
                return None
            self.i += 3
            return (False,)
        if member not in ("type", "reference", "library_link") or len(rest) < 2 or rest[0][1] not in ("==", "!=") or rest[1][0] != "str":
            return None
        op, wanted = rest[0][1], rest[1][1][1:-1]
        self.i += 2
        if member != "type" and not item.in_footprint:  # measured: neither == nor != holds, also with '*' or ''
            return (False,)
        have = item.type if member == "type" else item.reference if member == "reference" else item.library_link
        if have is None:
            return (None,)
        if not _may_equal(wanted, have):
            return (op != "==",)
        if member == "type" and not _wild(wanted):  # measured: no case in the comparison, and wildcards count
            return (op == "==",)
        return (None,)

    def _skip_operand(self) -> None:
        """Consume the rest of a comparison or call this evaluator does not model."""
        if self.peek() == ("op", "("):
            depth = 0
            while True:
                kind, value = self.take()
                depth += (value == "(") - (value == ")")
                if depth == 0:
                    break
        elif self.peek()[1] in ("==", "!="):
            self.take()
            kind, value = self.take()
            if kind == "word" and self.peek() == ("op", "("):
                self._skip_operand()


def evaluate(condition: str | None, a: NetCtx, b: NetCtx) -> bool | None:
    """Whether ``condition`` holds with ``A`` and ``B`` as given: True, False, or None when it
    depends on something this evaluator does not model (item type, layer, a wildcard, a syntax it
    does not know). No condition holds everywhere."""
    if condition is None or not condition.strip():
        return True
    if "\\" in condition:
        return None  # an escape this module does not read
    try:
        return _Evaluator(_cond_tokens(condition), a, b).parse()
    except (_Unsupported, RecursionError):
        return None


def _may_equal(wanted: str, have: str) -> bool:
    """Whether KiCad's == may hold for the two texts, read as widely as can be: no case, ``*`` and ``?`` any run."""
    if not (wanted.isascii() and have.isascii()):
        return True
    pattern = "".join(".*" if c == "*" else ".?" if c == "?" else re.escape(c) for c in wanted)
    return re.fullmatch(pattern, have, re.IGNORECASE | re.DOTALL) is not None


def cannot_match(condition: str | None, a: NetCtx, b: NetCtx) -> bool:
    """True only when a rule with ``condition`` can hold for the two items in neither order (issue 725): the condition
    is read completely, as KiCad loads it, and is False by what is known of the items and nets."""
    if not condition or "${" in condition or "@{" in condition or condition_problem(condition) is not None:
        return False
    return matches(condition, a, b) is False


def matches(condition: str | None, a: NetCtx, b: NetCtx) -> bool | None:
    """The rule's reading for two nets, A and B in either order (measured: both orders match)."""
    return _or(evaluate(condition, a, b), evaluate(condition, b, a))


# --- the managed pair-clearance block -------------------------------------------------

BLOCK_BEGIN = "# >>> boardproof pair clearances (managed by propose_board_rules and confirm_board_rules; change them there) >>>"
BLOCK_END = "# <<< boardproof pair clearances <<<"
RULE_PREFIX = "boardproof pair clearance: "
MAX_CLASS_NAME = 200
_BAD_CLASS_CHARS = re.compile(r"['\"\\\x00-\x1f\x7f]")


def class_name_problem(name: Any) -> str | None:
    """Why a net class name cannot go into a rule condition, or None."""
    if not isinstance(name, str) or not name:
        return "a net class name must be a non-empty string"
    if name != name.strip():
        return f"net class {name!r} has leading or trailing whitespace"
    if len(name) > MAX_CLASS_NAME:
        return f"net class {name[:30]!r}... is longer than {MAX_CLASS_NAME} characters"
    if _BAD_CLASS_CHARS.search(name):
        return f"net class {name!r} holds a quote, a backslash or a control character, which a rule condition cannot carry"
    if "," in name:
        return f"net class {name!r} holds a comma, which KiCad reads as the join of two classes"
    if "*" in name or "?" in name:
        return f"net class {name!r} holds * or ?, which KiCad reads as a wildcard in a condition (measured: 'Ma*' matched Mains)"
    return None


def pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def pair_name(a: str, b: str) -> str:
    return f"{RULE_PREFIX}{a} / {b}"


def pair_condition(a: str, b: str) -> str:
    return f"A.NetClass == '{a}' && B.NetClass == '{b}'"


def format_mm(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".") + "mm"


def representable(value: float) -> bool:
    """A clearance this module writes exactly: positive, at most four decimals."""
    return value > 0 and abs(round(value, 4) - value) < 1e-12 and round(value, 4) > 0


def render_block(pairs: dict[tuple[str, str], float], newline: str = "\n") -> str:
    lines = [BLOCK_BEGIN]
    for (a, b), value in sorted(pairs.items()):
        lines += [
            f'(rule "{pair_name(a, b)}"',
            f'\t(condition "{pair_condition(a, b)}")',
            f"\t(constraint clearance (min {format_mm(value)}))",
            ")",
        ]
    lines.append(BLOCK_END)
    return newline.join(lines) + newline


def _line_starts(text: str) -> list[tuple[int, str]]:
    out, pos = [], 0
    for line in text.splitlines(keepends=True):
        out.append((pos, line.strip()))
        pos += len(line)
    return out


def split_block(text: str) -> tuple[int, int, dict[tuple[str, str], float], list[str]] | None:
    """The managed block of ``text``: ``(start, end, pairs, problems)`` with ``text[start:end]`` the
    whole block, markers and trailing line break included; None when there is none. ``problems`` is
    non-empty when the block was edited by hand (the caller refuses then, so a hand edit is never
    silently overwritten) or its markers are not a clean begin/end pair."""
    starts = _line_starts(text)
    begins = [(p, i) for i, (p, s) in enumerate(starts) if s == BLOCK_BEGIN]
    ends = [(p, i) for i, (p, s) in enumerate(starts) if s == BLOCK_END]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0][1] < begins[0][1]:
        return 0, 0, {}, [f"the managed block markers are not exactly one begin followed by one end ({len(begins)} begin, {len(ends)} end)"]
    start = begins[0][0]
    end_line = text.splitlines(keepends=True)[ends[0][1]]
    end = ends[0][0] + len(end_line)
    inner = text[start + len(text[start:].splitlines(keepends=True)[0]) : ends[0][0]]
    tree, problems = tokenize_checked(inner)
    problems = list(problems)
    pairs: dict[tuple[str, str], float] = {}
    for node in tree:
        parsed = _managed_rule(node)
        if parsed is None:
            problems.append(f"something other than a pair-clearance rule inside the block: {render(node)[:80]}")
            continue
        key, value = parsed
        if key in pairs:
            problems.append(f"the pair {key[0]} / {key[1]} is in the block twice")
        pairs[key] = value
    return start, end, pairs, [f"the managed block was changed by hand: {p}" for p in problems]


_COND_CANON = re.compile(r"^A\.NetClass == '([^']+)' && B\.NetClass == '([^']+)'$")


def _managed_rule(node: Any) -> tuple[tuple[str, str], float] | None:
    if not (isinstance(node, list) and len(node) == 4 and atom(node[0]) == "rule"):
        return None
    name, cond, cons = node[1], node[2], node[3]
    if not (isinstance(name, Str) and name.startswith(RULE_PREFIX)):
        return None
    if not (isinstance(cond, list) and len(cond) == 2 and atom(cond[0]) == "condition" and isinstance(cond[1], Str)):
        return None
    match = _COND_CANON.match(str(cond[1]))
    if not match:
        return None
    a, b = match.groups()
    if str(name) != pair_name(a, b) or pair_key(a, b) != (a, b):
        return None
    if not (isinstance(cons, list) and len(cons) == 3 and atom(cons[0]) == "constraint" and atom(cons[1]) == "clearance"):
        return None
    inner = cons[2]
    if not (isinstance(inner, list) and len(inner) == 2 and atom(inner[0]) == "min"):
        return None
    mm = _length(inner[1:])
    if mm is None:
        return None
    return (a, b), mm


def _managed_rule_names(text: str) -> set[str]:
    block = split_block(text) if BLOCK_BEGIN in text else None
    if not block:
        return set()
    return {pair_name(a, b) for (a, b) in block[2]}


def newline_of(text: str | None) -> str:
    return "\r\n" if text and "\r\n" in text else "\n"


def with_pairs(text: str | None, pairs: dict[tuple[str, str], float]) -> str:
    """``text`` with the managed block replaced by ``pairs`` (appended after everything else when
    there is none; removed when ``pairs`` is empty). The rest of the text is kept byte for byte.
    A missing file becomes ``(version 1)`` plus the block. Raises ``ValueError`` on a hand-edited
    block (``split_block`` problems)."""
    newline = newline_of(text)
    if text is None:
        text = "(version 1)" + newline
    block = split_block(text)
    if block is not None and block[3]:
        raise ValueError("; ".join(block[3]))
    new_block = render_block(pairs, newline) if pairs else ""
    if block is not None:
        start, end = block[0], block[1]
        before = text[:start]
        if not new_block and before.endswith(newline * 2):  # exactly the blank line that separated the block
            before = before[: -len(newline)]
        return before + new_block + text[end:]
    if not pairs:
        return text
    body = text if text.endswith(("\n", "\r")) or not text else text + newline
    blank = newline if body.strip() else ""
    return body + blank + new_block


def outside_block(text: str) -> str:
    """The text without the managed block: what a pair change must leave byte for byte."""
    block = split_block(text) if BLOCK_BEGIN in text or BLOCK_END in text else None
    return text if not block else text[: block[0]] + text[block[1] :]


# --- does KiCad load the file? ---------------------------------------------------------------

PROBE_RULES = (
    '(rule "boardproof_probe_track" (constraint track_width (min 1000mm)))',
    '(rule "boardproof_probe_hole" (constraint hole_size (min 1000mm)))',
)
_BOARD_HAS_TARGET = re.compile(r"\((?:segment|arc|via)\b|\(drill\s+(?!\(offset\b)")  # an offset alone is no hole


def save_probed(scratch: Path, dru_text: str, rules: tuple[str, ...] = PROBE_RULES) -> None:
    """Write ``dru_text`` with ``rules`` at its end as the rules file of the SCRATCH board copy ``scratch``. They start on a new line for KiCad too, for which a comment ends at an LF
    and runs on over a lone CR."""
    newline = newline_of(dru_text)
    gap = "" if dru_text.endswith("\n") or not dru_text else newline
    probed = dru_text + gap + newline.join(rules) + newline
    write_layer.save_bytes(probed.encode("utf-8"), scratch.with_suffix(DRU_SUFFIX), verify=lambda _p: None)


def probe_result(report: dict, pcb_path: Path) -> dict:
    """What a DRC report under the probe rules of ``save_probed`` shows, as ``load_probe`` returns it."""
    if any("boardproof_probe" in json.dumps(v) for v in report.get("violations", [])):
        return {"loaded": True, "reason": "the probe rules at the end of the file fired"}
    board = Path(pcb_path).read_text(encoding="utf-8", errors="replace")
    if _BOARD_HAS_TARGET.search(board):
        return {
            "loaded": False,
            "reason": (
                "KiCad ignored the rules file: the probe rules at its end did not fire on a board that has tracks, "
                "vias or holes (a defect in any rule drops every rule of the file, silently)"
            ),
        }
    return {"loaded": None, "reason": "the board has no track, via or hole the probe rules could fire on"}


def load_probe(pcb_path: Path, dru_text: str, drc: Any, *, max_bytes: int | None = None) -> dict:
    """Does ``kicad-cli`` load ``dru_text`` as the rules file of ``pcb_path``? One DRC run on a
    scratch copy of the project whose rules file is ``dru_text`` plus two probe rules at its end
    (a track width and a hole size no board meets): they fire only when KiCad read the file to its
    end, because a single defect makes it drop every rule (module docstring). ``drc`` is the
    ``run_drc`` function. Returns ``{"loaded": True|False|None, "reason": ...}``; None means the
    board has no track, via or hole the probes could fire on, so nothing can be concluded."""
    from boardproof import checkpoint

    scratch = Path(tempfile.mkdtemp(prefix="boardproof_dru_probe_"))
    try:
        copy = checkpoint.copy_project(Path(pcb_path), scratch / "p", max_bytes=max_bytes)
        save_probed(copy, dru_text)
        return probe_result(drc(copy, refill_zones=False, schematic_parity=False), pcb_path)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
