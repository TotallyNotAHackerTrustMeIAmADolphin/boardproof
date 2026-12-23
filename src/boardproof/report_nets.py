"""The net of a kicad-cli DRC report item, as the board file names it (issue 593).

A board file stores a net name with KiCad's escapes (``/VPP{slash}MCLR``); a report prints the resolved text
(``Pad 1 [/VPP/MCLR] of J1 on F.Cu``). Whoever compares the two goes through :class:`BoardNets`. The rule of
:func:`printed` is measured with kicad-cli 10.0.9 (every escape word, and 2700 random names of braces, escapes and
markup characters): an escape word resolves anywhere except right behind ``~ ^ _ $``, in one pass.

A name that cannot be told is ``None``, never a guess: two nets of the board that print alike (``A{slash}B`` and
``A/B``), a text that holds the bracketed name of more than one net (a pad, zone or footprint may itself be called
``[GND]``; only a part of a longer name, as ``[0]`` in ``[D[0]]``, is no second one), a net the board does not have, an unreadable item. ``None`` is not "another net": a caller that looks for
the links of one net has no proof while a link is ``None``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from boardproof import raw_geometry
from boardproof.schematic_readability import _ESCAPES

_PRINTED = {**_ESCAPES, "{return}": "\n"}
_ESCAPE = re.compile(r"(?<![~^_$])(?:" + "|".join(map(re.escape, _PRINTED)) + ")")


def printed(name: str) -> str:
    """The text kicad-cli prints for a net name of a board file."""
    return _ESCAPE.sub(lambda m: _PRINTED[m.group()], name)


def _may_be_kicads(text: str, start: int) -> bool:
    """False when the bracket at ``start`` cannot be the one KiCad puts around the net: an ASCII character other than a
    space or a single quote stands right before it. In the pad, track, via and zone texts of all translations installed with
    KiCad 10.0.9 that place holds a space, a single quote, a non-ASCII character or the start of the text. The shape text
    of Mexican Spanish has a letter there (``Rectángulo[GND] en F.Cu``), but no field before it that could hold a bracket.
    What follows the net tells nothing: a comma in Lithuanian, the reference itself in Korean."""
    before = text[start - 1 : start]
    return before in ("", "'") or before.isspace() or not before.isascii()


class BoardNets:
    """The net names of one board, looked up by what a report prints. ``uuids`` (item uuid to net name) decides
    first where a caller has it; a pad without a uuid in the file gets a new one per kicad-cli run."""

    def __init__(self, names: Iterable[str], uuids: Mapping[str, str] | None = None) -> None:
        self.names = frozenset(names) - {""}
        self._uuids = dict(uuids or {})
        self._by_text: dict[str, set[str]] = {}
        for name in self.names:
            self._by_text.setdefault(printed(name), set()).add(name)

    @classmethod
    def of_board(cls, root: Any, uuids: Mapping[str, str] | None = None) -> BoardNets:
        """Every net a parsed board names anywhere (net table, pads, copper, zones, graphics); an unknown form of
        a net node raises ``RawGeometryError``."""
        table = raw_geometry.net_table(root)
        return cls((raw_geometry.net_node_name(n, table) for n in root.find_all("net")), uuids)

    def of_item(self, item: Any) -> str | None:
        """The net of one report item, or None when it is not exactly one net of the board."""
        if not isinstance(item, dict):
            return None
        known = self._uuids.get(str(item.get("uuid")))
        if known:
            return known if known in self.names else None
        text = str(item.get("description") or "")
        opens = [i for i, c in enumerate(text) if c == "["]
        closes = [i for i, c in enumerate(text) if c == "]"]
        # Every bracketed stretch, not the first one: a net name may hold brackets itself (D[0], I[J).
        spans = [(a, b) for a in opens for b in closes if a < b and text[a + 1 : b] in self._by_text]
        # The [0] of [D[0]] is a part of that name. A stretch is left out only when it lies in a longer match that starts earlier and cannot be
        # KiCad's own bracket. Being inside alone is no reason: a longer match may span a pad number and a reference.
        found = {
            n for a, b in spans
            if _may_be_kicads(text, a) or not any(c < a and b <= d for c, d in spans)
            for n in self._by_text[text[a + 1 : b]]
        }
        return found.pop() if len(found) == 1 else None

    def of_entry(self, entry: Any) -> str | None:
        """The net of one unconnected entry: all its items are on it, or None."""
        items = entry.get("items") if isinstance(entry, dict) else None
        if not isinstance(items, list) or not items:
            return None
        nets = {self.of_item(i) for i in items}
        return nets.pop() if len(nets) == 1 else None
