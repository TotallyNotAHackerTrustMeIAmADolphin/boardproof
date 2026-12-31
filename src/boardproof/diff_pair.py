"""KiCad's clearance rule inside a differential pair (ticket 890), measured with kicad-cli 10.0.9. Not looked at here,
so the caller has to deal with them: custom rules of a ``.kicad_dru``, a net class stored in the board file (it replaces
the project's) and a local clearance of a pad or footprint.
"""

from __future__ import annotations


def coupled(net_a: str, net_b: str) -> bool:
    """Whether KiCad takes the two nets for one differential pair (as ``DRC_ENGINE::MatchDpSuffix``): read from the end
    over digits and underscores, the first other character is + or -, P or N, and ``net_b`` is ``net_a`` with the other one."""
    i = len(net_a.rstrip("0123456789_")) - 1
    other = {"+": "-", "-": "+", "P": "N", "N": "P"}.get(net_a[i]) if i >= 0 else None
    return other is not None and net_b == net_a[:i] + other + net_a[i + 1:]


def clearance(own_a: float, gap_a: float | None, profile_a: bool, own_b: float, gap_b: float | None, profile_b: bool,
              board_min: float) -> tuple[float, float] | None:
    """For two ``coupled`` nets: ``own`` the net's class clearance, ``gap`` its class ``diff_pair_gap``, ``profile`` whether
    any of its classes has a tuning profile. None: the pair gap does not apply, the ordinary clearance holds. Otherwise
    ``(low, high)``, never below the board minimum and equal where the clearance is decided: a pair gap below that net's
    own class clearance replaces both clearances. Two such gaps that differ, a negative one or a tuning profile are not
    decided."""
    if profile_a or profile_b or any(g is not None and g < 0 for g in (gap_a, gap_b)):
        return board_min, max(own_a, own_b, board_min)
    gaps = [max(g, board_min) for g, own in ((gap_a, own_a), (gap_b, own_b)) if g is not None and g < own]
    return (min(gaps), max(gaps)) if gaps else None
