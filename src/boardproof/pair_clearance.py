"""The clearance KiCad applies between two nets from their net classes and the board minimum, the differential pair rule
included (ticket 890). Measured with kicad-cli 10.0.9. Custom rules of a ``.kicad_dru`` come before all of this and are
not looked at here, and neither is a local clearance of a pad or footprint: the caller has to deal with both.
"""

from __future__ import annotations

from typing import NamedTuple


class NetValues(NamedTuple):
    """What the effective net class of one net states. ``clearance`` None: not stated. ``pair_gap`` None: no pair gap."""

    clearance: float | None
    pair_gap: float | None = None
    tuning_profile: bool = False


def net_values(project: dict, net: str) -> NetValues:
    """``NetValues`` of ``net`` in a ``.kicad_pro`` as read by ``rule_files``; raises on a net class pattern that is not
    supported."""
    from boardproof import board_rules  # lazy: board_rules may import this module

    names = [*board_rules._netclass_chain(project, net), "Default"]
    return NetValues(board_rules._net_value(project, net, "clearance")[0], board_rules._net_value(project, net, "diff_pair_gap")[0],
                     any((board_rules._class_by_name(project, n) or {}).get("tuning_profile") for n in names))


def is_pair(a: str, b: str) -> bool:
    """Whether KiCad takes the two nets for one differential pair (as ``DRC_ENGINE::MatchDpSuffix``): read from the end
    over digits and underscores, the first other character is + or -, P or N, and ``b`` is ``a`` with the other one."""
    i = len(a.rstrip("0123456789_")) - 1
    other = {"+": "-", "-": "+", "P": "N", "N": "P"}.get(a[i]) if i >= 0 else None
    return other is not None and b == a[:i] + other + a[i + 1:]


def limits(a: str, b: str, values_a: NetValues, values_b: NetValues, board_minimum: float) -> tuple[float | None, float | None]:
    """``(low, high)``: the clearance between nets ``a`` and ``b`` lies in ``low``..``high``, the two equal where it is
    decided; ``(None, None)`` when a class clearance is not stated. For a pair, the pair gap of a net's class where it is
    below that class's own clearance replaces both clearances; else the larger class clearance. Never below the board
    minimum. Two such pair gaps that differ, a negative one or a tuning profile are not decided."""
    if values_a.clearance is None or values_b.clearance is None:
        return None, None
    need = max(board_minimum, values_a.clearance, values_b.clearance)
    if not is_pair(a, b):
        return need, need
    gaps: list[float] = []
    for values in (values_a, values_b):
        if values.tuning_profile or (values.pair_gap is not None and values.pair_gap < 0):
            return board_minimum, need
        if values.pair_gap is not None and values.pair_gap < values.clearance:
            gaps.append(max(values.pair_gap, board_minimum))
    return (min(gaps), max(gaps)) if gaps else (need, need)
