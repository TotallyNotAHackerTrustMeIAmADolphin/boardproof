"""Whether the solder mask covers a via, per side, read from the board's tokens as KiCad reads them (GitHub issue 779).

The one reader of a via's tenting. Every form below is measured with the mask plot of kicad-cli 10.0.9
(``tests/test_via_tenting.py``).

A via's ``(tenting ...)``: ``(front yes|no|none) (back ...)`` or the older words ``front``, ``back``, ``none``. A side
that says nothing, or ``none``, is as the board says. The word ``none`` also drops the words before it.

The board setup: covered unless it says otherwise. Its ``(tenting ...)`` sets both sides, and a side it does not say yes
to is open. The old plot option ``(pcbplotparams (viasonmask yes|true|no|false))`` also sets both sides: yes leaves the
vias open. Of the two, the later one counts.

In one token, and between several ``(tenting ...)`` tokens, the last one counts; a later token replaces the whole.

Any other content of a ``(tenting ...)`` or ``(viasonmask ...)`` is not known, a quoted word too, and so is a second
``(setup ...)``: the side counts as open and the reason says why. kicad-cli loads no board with such a content that was
tried; it does load a second setup. Tokens of other names are not looked at.
"""

from __future__ import annotations

from typing import Any, NamedTuple

SIDES = ("front", "back")
_PLOT_OPTION = {"yes": False, "true": False, "no": True, "false": True}  # viasonmask value: are the vias covered


class BoardTenting(NamedTuple):
    covered: dict[str, bool]
    unknown: str | None  # why the board setup is not known


def _lists(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _word(node: Any) -> str:
    """The atom ``node``, or "" for a list or a quoted word: kicad-cli loads none of those here."""
    return str(node.value) if node.is_atom and not node._originally_quoted else ""


def _value(node: Any) -> str:
    """The one word ``node`` holds, or ""."""
    return _word(node.children[0]) if len(node.children) == 1 else ""


def _token(node: Any) -> dict[str, bool | None] | None:
    """One ``(tenting ...)``: per side True, False or None (it does not say); None for a form that is not known."""
    said: dict[str, bool | None] = dict.fromkeys(SIDES)
    words = [_word(c) for c in node.children if c.is_atom]
    parts = [c for c in node.children if not c.is_atom]
    if words and parts:
        return None
    for word in words:
        if word == "none":
            said = dict.fromkeys(SIDES)
        elif word in SIDES:
            said[word] = True
        else:
            return None
    for part in parts:
        value = _value(part)
        if part.name not in SIDES or value not in ("yes", "no", "none"):
            return None
        said[part.name] = {"yes": True, "no": False, "none": None}[value]
    return said


def board_tenting(root: Any) -> BoardTenting:
    """What the board at ``root`` says for the vias that do not say themselves."""
    covered = dict.fromkeys(SIDES, True)
    setups = _lists(root, "setup")
    if len(setups) > 1:
        return BoardTenting(covered, "the board setup is stated more than once")
    for node in (c for setup in setups for c in setup.children if not c.is_atom):
        if node.name == "tenting":
            said = _token(node)
            if said is None:
                return BoardTenting(covered, "the (tenting ...) of the board setup is not read")
            covered = {side: said[side] is True for side in SIDES}
        elif node.name == "pcbplotparams":
            for option in _lists(node, "viasonmask"):
                value = _value(option)
                if value not in _PLOT_OPTION:
                    return BoardTenting(covered, "the (viasonmask ...) of the board setup is not read")
                covered = dict.fromkeys(SIDES, _PLOT_OPTION[value])
    return BoardTenting(covered, None)


def covers(via: Any, board: BoardTenting, side: str) -> tuple[bool, str | None]:
    """Whether the mask covers ``via`` on ``side`` ("front"/"back"), and why it is not known (then it counts as open)."""
    said: dict[str, bool | None] = dict.fromkeys(SIDES)
    for node in _lists(via, "tenting"):
        found = _token(node)
        if found is None:
            return False, "the (tenting ...) of the via is not read"
        said = found
    own = said[side]
    if own is not None:
        return own, None
    if board.unknown:
        return False, board.unknown
    return board.covered[side], None
