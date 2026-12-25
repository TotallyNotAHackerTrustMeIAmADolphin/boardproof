"""The custom rule that keeps the pads of other nets away from test points (GitHub issue 667).

``propose_board_rules`` / ``confirm_board_rules`` write it (``testpoint_probe_mm``) as one managed block of the
``.kicad_dru``, so that DRC and ``verify_board`` hold the probe distance ``check_testpoint_distances`` measures.
Measured with kicad-cli 10.0.9 (``tests/test_testpoint_rule.py``):

* **``physical_clearance``, not ``clearance``.** A ``clearance`` rule replaces the net class clearance and the board
  minimum of the pairs it matches. This type is checked beside them: a rule of 0.05 mm leaves both in force.
* **The block stands directly after the ``(version N)`` line.** Of several matching ``physical_clearance`` rules the last
  in the file wins, so there it cannot lower a rule somebody wrote; a later rule can override it.
* **Test points as ``alignment_offsets.basis_as_test_point`` finds them:** ``TP<digit>`` or a library id naming TestPoint
  (``A.Library_Link`` of a pad is the library id of its footprint). KiCad ignores the case of ``TP`` too.
* Pad against pad: tracks, vias and zones are not held away. Two pads without a net count as two nets, as in the check
  (``A.Net != B.Net`` alone is false for them). A pad without copper (NPTH, mask only) counts for KiCad, not for the check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from boardproof import dru

BEGIN = "# >>> boardproof test point rule (managed by propose_board_rules and confirm_board_rules; change it there) >>>"
END = "# <<< boardproof test point rule <<<"
NAME = "boardproof test point probe"
KIND = "physical_clearance"
_SAME_KIND = (KIND, "mechanical_clearance")  # measured: two names of one constraint, the last matching rule of either wins
CONDITION = (
    "(" + " || ".join(f"A.Reference == 'TP{digit}*'" for digit in range(10)) + " || A.Library_Link == '*TestPoint*')"
    " && A.Type == 'Pad' && B.Type == 'Pad' && (A.Net != B.Net || A.NetName == '')"
)
_VERSION_LINE = re.compile(r"(?m)^[ \t]*\(version[ \t]+[0-9]+\)[ \t]*(?:\r?\n|\Z)")
_MIN = re.compile(r"\(min ([0-9]+(?:\.[0-9]+)?)mm\)")


@dataclass(frozen=True)
class Block:
    first: int  # text[first:after] is the block, its line break included
    after: int
    mm: float
    problem: str | None = None  # why the block is not the one this module writes, at a place where it lowers nothing


def render(mm: float, newline: str = "\n") -> str:
    lines = (BEGIN, f'(rule "{NAME}"', f'\t(condition "{CONDITION}")', f"\t(constraint {KIND} (min {dru.format_mm(mm)}))", ")", END)
    return newline.join(lines) + newline


def _rules_of_kind(text: str) -> list[str]:
    return [rule.name for rule in dru.parse(text)[0] if any(c.kind in _SAME_KIND for c in rule.constraints)]


def read(text: str | None) -> Block | None:
    """The managed block of ``text``; None when there is none."""
    if text is None or (BEGIN not in text and END not in text):
        return None
    start, stop = text.find(BEGIN), text.find(END)
    if text.count(BEGIN) != 1 or text.count(END) != 1 or stop < start:
        return Block(0, 0, 0.0, "the begin and end line of the managed test point rule do not pair up")
    stop += len(END)
    end = stop + (2 if text.startswith("\r\n", stop) else 1 if text.startswith("\n", stop) else 0)
    body = text[start:end]
    found = _MIN.search(body)
    mm = float(found[1]) if found else 0.0
    if (start and text[start - 1] != "\n") or not any((body + tail) == render(mm, nl) for nl in ("\n", "\r\n") for tail in ("", nl)):
        return Block(start, end, mm, "the managed test point rule was changed by hand")
    if before := _rules_of_kind(text[:start]):
        return Block(start, end, mm, f"the managed test point rule stands after the rule(s) {before} of the same type, which it overrides")
    return Block(start, end, mm)


def without(text: str) -> str:
    """The text without the managed block, every other byte kept."""
    block = read(text)
    return text if block is None else text[: block.first] + text[block.after :]


def later_rules(text: str) -> list[str]:
    """The other rules of the same type: all stand after the block and win where they match."""
    return _rules_of_kind(without(text))


def with_distance(text: str | None, mm: float) -> str | None:
    """``text`` with the rule at ``mm`` (0: without the rule), every other byte kept. A missing file becomes
    ``(version 1)`` plus the block. ``ValueError`` on a block that is not this module's or a file without a version line."""
    block = read(text)
    if block is not None and block.problem:
        raise ValueError(block.problem)
    if text is None:
        return "(version 1)\n" + render(mm) if mm else None
    rule = render(mm, dru.newline_of(text)) if mm else ""
    if block is not None:
        return text[: block.first] + rule + text[block.after :]
    if not mm:
        return text
    line = _VERSION_LINE.search(text)
    if line is None:
        raise ValueError("the rules file has no line that holds (version N) and nothing else, after which the rule is written")
    head = text[: line.end()]
    if dru.parse(head)[0]:
        raise ValueError("a rule stands before the (version N) line, and KiCad ignores such a rules file whole")
    return head + ("" if head.endswith("\n") else dru.newline_of(text)) + rule + text[line.end() :]


def only_adds(old: str | None, new: str | None) -> bool:
    """Whether ``new`` is ``old`` plus the managed rule, or with its distance not lowered, and nothing else: every
    other rule stays, stands after it and wins where it matches, so nothing is loosened."""
    now, before = read(new), read(old)
    if now is None or now.problem or (before is not None and (before.problem or before.mm > now.mm)):
        return False
    try:
        return with_distance(old, now.mm) == new
    except ValueError:
        return False


def is_own(rule: dru.Rule) -> bool:
    """Whether the whole parsed rule is the one this module writes, at whatever distance: it holds between two pads only."""
    mm = rule.constraints[0].min_mm if rule.constraints else None
    return mm is not None and rule.text == dru.parse(render(mm))[0][0].text
