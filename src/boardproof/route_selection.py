"""Which nets ``propose_route_with_retry`` routes (issue 931).

The routers' copper on a left-out net is never applied, whatever the router was told. A net with a filled pour is left
to it when KiCad's DRC with refilled zones lists no open connection of the net; what that run cannot tell refuses the
call by name. ``verify_board`` is not touched: it counts every open item.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from boardproof import board_rules, drc_limits, raw_geometry, report_nets

OPEN_ENDS_NAMED = 10
# A name KiCadRoutingTools could read as a pattern, an exclusion or a flag is not handed to it.
_PATTERN = ("*", "?", "[", "\\")


class Refused(ValueError):
    """The selection cannot be made; the text says why and what to pass instead."""


@dataclass
class Selection:
    left_out: frozenset[str] = frozenset()
    routed: tuple[str, ...] = ()
    open_before: Counter = field(default_factory=Counter)
    poured: frozenset[str] = frozenset()  # the left-out nets that are left to their pour
    report: dict = field(default_factory=dict)  # the answer's ``net_selection``
    before_complete: bool = True  # KiCad's list before the route is whole and every entry names its net

    def router_nets(self) -> tuple[str, ...]:
        """The ``--nets`` of KiCadRoutingTools: the routed names when each reads as itself, else every net."""
        plain = all(n == n.strip() and not n.startswith(("-", "!")) and not any(c in n for c in _PATTERN)
                    for n in self.routed)
        return self.routed if self.left_out and plain else ("*",)

    def keep(self, specs: list[dict]) -> list[dict]:
        return [s for s in specs if s.get("net") not in self.left_out]

    def keep_keys(self, expected: list | None) -> list | None:
        """The same cut on ``expected_copper`` keys, whose last entry is the net."""
        return None if expected is None else [k for k in expected if k[-1] not in self.left_out]

    def keep_status(self, status: dict) -> dict:
        """``routing_status()`` without the pads of left-out nets: they are not the router's failures."""
        pads = status.get("unrouted_pads") or []
        return {**status, "unrouted_pads": [p for p in pads if len(p) < 3 or str(p[2]) not in self.left_out]}

    def counted_open(self, summary: dict) -> dict:
        """``summary`` for ranking: the connections of a left-out net that were open before do not count; those the
        route opens (a pour that new tracks cut) do. Without a whole list from before, no connection of a left-out net
        counts, as which of them are new is not known; a cut or unnamed list after the route keeps the full count."""
        after = summary.get("open_links_by_net", {})
        if not self.left_out or not summary.get("open_nets_complete"):
            return summary
        old = self.open_before if self.before_complete else after
        excused = sum(min(old.get(n, 0), after.get(n, 0)) for n in self.left_out)
        names = [n for n in summary.get("open_nets", [])
                 if n not in self.left_out or after.get(n, 0) > old.get(n, 0)]
        return {**summary, "unconnected_count": summary.get("unconnected_count", 0) - excused, "open_nets": names}

    def note(self, summary: dict | None) -> str:
        """Sentences for the proposal's warning about the left-out nets."""
        after = (summary or {}).get("open_links_by_net") or {}
        said = ""
        # More than a whole "before" list held is new, also when the list after is cut; without it nothing is claimed.
        opened = sorted(n for n in self.left_out if self.before_complete and after.get(n, 0) > self.open_before[n])
        if opened:
            said += (f"This route OPENS connections of left-out net(s) {', '.join(opened)} (a pour that new tracks "
                     "cut): route again with route_poured_nets=True or finish them by hand. ")
        if self.left_out and not (self.before_complete and (summary or {}).get("open_nets_complete")):
            said += (f"It is not known whether this route opened connections of the left-out net(s) "
                     f"{', '.join(sorted(n for n in self.left_out if not n.startswith('unconnected-(')))} (KiCad's list of open connections is cut off or an entry "
                     "names no net): verify_board counts them. ")
        if still := sorted(n for n in self.left_out if self.open_before[n]):
            said += f"Left out and still open, not counted as the router's failures: {', '.join(still)}. "
        return said


def has_stored_fill(zone: Any) -> bool:
    """A non-empty ``filled_polygon`` or legacy ``fill_segments`` in a raw zone node."""
    for fill in zone.children:
        if not fill.is_atom and fill.name in ("filled_polygon", "fill_segments"):
            pts = raw_geometry.child(fill, "pts")
            if pts is not None and any(not p.is_atom for p in pts.children):
                return True
    return False


def poured_nets(root: Any) -> set[str]:
    """Nets of the top-level zones with a stored fill, teardrops apart, read from raw nodes."""
    table = raw_geometry.net_table(root)
    found: set[str] = set()
    for zone in root.children:
        if zone.is_atom or zone.name != "zone":
            continue
        attr = raw_geometry.child(zone, "attr")
        if attr is not None and raw_geometry.child(attr, "teardrop") is not None:
            continue
        if has_stored_fill(zone) and (name := raw_geometry.net_name(zone, table)):
            found.add(name)
    return found


def check_request(root: Any, nets: list[str] | None, skip_nets: list[str] | None) -> set[str]:
    """Every net name of the board; refuses a request that does not fit it."""
    if nets is not None and skip_nets is not None:
        raise Refused("pass nets (route only these) or skip_nets (route all but these), not both")
    if nets is not None and not nets:
        raise Refused("nets is empty, so there is nothing to route; leave it out to route every net")
    known = board_rules._board_net_names(None, root)
    asked = nets if nets is not None else skip_nets or []
    if unknown := sorted({n for n in asked if n not in known}):
        raise Refused(f"unknown net name(s) {', '.join(map(repr, unknown))}: the board has no such net (names are "
                      "matched exactly, as the board file holds them, for example '/GND' for a sheet net)")
    return known


def select(root: Any, before: dict, nets: list[str] | None, skip_nets: list[str] | None,
           route_poured_nets: bool) -> Selection:
    """The selection for the board ``root``, whose DRC report with refilled zones is ``before``."""
    known = check_request(root, nets, skip_nets)
    board = report_nets.BoardNets.of_board(root)
    entries = before["unconnected_items"]
    open_before: Counter = Counter()
    ends: dict[str, list[str]] = {}
    unnamed = 0
    cut = len(entries) >= drc_limits.list_limit("unconnected_items")
    for entry in entries:
        net = board.of_entry(entry)
        if net is None:
            unnamed += 1
            continue
        open_before[net] += 1
        ends.setdefault(net, []).append(" to ".join(str(i.get("description")) for i in entry["items"]))
    asked_out = set(skip_nets or [])
    not_asked = set() if nets is None else known - set(nets)
    left = asked_out | not_asked
    pours = sorted(poured_nets(root) - left)
    to_pour: list[str] = []
    despite: list[dict] = []
    if pours and nets is None and not route_poured_nets:
        if unclear := [n for n in pours if not open_before[n] and (cut or unnamed)]:
            why = "KiCad cut its list of open connections off" if cut else f"{unnamed} open connection(s) name no net"
            raise Refused(
                f"whether the pour reaches every pad of {', '.join(unclear)} is not known ({why}): name the net(s) "
                "in skip_nets to leave them to the pour, or pass route_poured_nets=True to route them")
        for net in pours:
            if open_before[net]:
                despite.append({"net": net, "open_connections": open_before[net],
                                **({"at_least": True} if cut or unnamed else {}),
                                "open_at": ends[net][:OPEN_ENDS_NAMED]})
            else:
                to_pour.append(net)
        left |= set(to_pour)
    routed = tuple(sorted(known - left))
    if not routed and left:
        raise Refused("every net of the board is left out, so there is nothing to route")

    report: dict = {}
    if skip_nets:
        report["left_out_by_skip_nets"] = sorted(asked_out)
    if nets is not None:
        report["routed_only"] = sorted(set(nets))
        report["left_out_not_in_nets"] = sorted(n for n in not_asked if not n.startswith("unconnected-("))
    if to_pour:
        report["left_to_pour"] = to_pour
        report["left_to_pour_note"] = (
            "These nets have a filled pour and KiCad lists no open connection of theirs, so the router lays no copper "
            "on them; route_poured_nets=True (or naming them in nets) routes them all the same.")
    if despite:
        report["routed_although_poured"] = despite
        report["routed_although_poured_note"] = (
            "The pour does not join everything on these nets, so they are routed; open_at names the two ends of each "
            f"open connection KiCad lists (at most {OPEN_ENDS_NAMED} per net). skip_nets leaves them out.")
    return Selection(left_out=frozenset(left), routed=routed, open_before=open_before, poured=frozenset(to_pour),
                     report=report, before_complete=not (cut or unnamed))
