"""Infer whole-box value bounds from a rounded full-board per-cell price."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from typing import Any, Iterable


BOARD_CELLS = 120
PRICE_STEP = 50
WHOLE_METRICS = {'avg_per_cell', 'total_cells', 'count', 'total_value'}


def value_interval(fact: dict[str, Any]) -> tuple[Fraction, Fraction]:
    """Return inclusive endpoints. At a rounding tie either display rule may apply."""
    center = Decimal(str(fact['value']))
    if not center.is_finite():
        raise ValueError('Invalid displayed value')
    if 'error' in fact:
        error = Decimal(str(fact['error']))
    elif fact['metric'] in {'avg_per_cell', 'avg_per_item'}:
        error = Decimal('0.5').scaleb(center.as_tuple().exponent)
    else:
        error = Decimal(0)
    if not error.is_finite() or error < 0:
        raise ValueError('Invalid displayed value or precision')
    value, radius = Fraction(center), Fraction(error)
    return value - radius, value + radius


def cell_mean_evidence(snapshot: dict[str, Any], conflicts: Iterable[str] = ()) -> dict[str, Any] | None:
    """Test every allowable cell count against the displayed mean and 50-coin lattice.

    Only confirmed, whole-box estimates participate. The visible cells and item
    count provide lower bounds on occupied space, never a full-box cell count.
    """
    facts = [fact for fact in snapshot.get('confirmed_clues', ())
             if fact.get('scope') == 'all' and fact.get('metric') in WHOLE_METRICS
             and fact.get('source') != 'candidate']
    keys = {f'all:None:{metric}' for metric in WHOLE_METRICS}
    if keys.intersection(conflicts):
        return {'status': 'conflict', 'reason': '同一全仓数值出现矛盾读数'}
    if not any(fact['metric'] == 'avg_per_cell' for fact in facts):
        return None

    board = snapshot.get('board') or {}
    visible = {
        tuple(pos) for pos in board.get('visible_cells', ())
        if isinstance(pos, (list, tuple)) and len(pos) == 2
        and all(type(axis) is int for axis in pos)
        and 1 <= pos[0] <= 10 and 1 <= pos[1] <= 12
    }
    min_cells, max_cells = max(1, len(visible)), BOARD_CELLS
    mean_lows, mean_highs = [], []
    total_low, total_high = PRICE_STEP, None
    for fact in facts:
        low, high = value_interval(fact)
        metric = fact['metric']
        if metric == 'avg_per_cell':
            mean_lows.append(low)
            mean_highs.append(high)
        elif metric == 'total_value':
            total_low = max(total_low, ceil(low))
            total_high = floor(high) if total_high is None else min(total_high, floor(high))
        else:
            if high < 1:
                return {'status': 'conflict', 'reason': '正格均价与全仓零件数或零占格冲突'}
            min_cells = max(min_cells, ceil(low))
            if metric == 'total_cells':
                max_cells = min(max_cells, floor(high))

    mean_low, mean_high = max(mean_lows), min(mean_highs)
    cells = []
    lower, upper = None, None
    for count in range(min_cells, max_cells + 1):
        first = ceil(max(total_low, count * mean_low) / Fraction(PRICE_STEP)) * PRICE_STEP
        last = floor(count * mean_high / PRICE_STEP) * PRICE_STEP
        if total_high is not None:
            last = min(last, (total_high // PRICE_STEP) * PRICE_STEP)
        if first <= last:
            cells.append(count)
            lower = first if lower is None else min(lower, first)
            upper = last if upper is None else max(upper, last)
    if not cells:
        return {'status': 'conflict', 'reason': '全仓格均价、占格或总价没有共同可行解'}
    return {'status': 'exact' if lower == upper else 'bounded',
            'low': lower, 'high': upper, 'possible_cells': cells}


def refine_cell_mean(snapshot: dict[str, Any], estimate: dict[str, Any] | None,
                     *, conflicts: Iterable[str] = ()) -> dict[str, Any] | None:
    """Preserve the original estimate unless a whole-box price is uniquely determined."""
    evidence = cell_mean_evidence(snapshot, conflicts)
    if evidence is None:
        snapshot.pop('cell_mean_evidence', None)
        return estimate
    snapshot['cell_mean_evidence'] = evidence
    if evidence['status'] == 'conflict':
        return None
    if evidence['status'] == 'exact':
        value = evidence['low']
        return {'source': 'cell_mean', 'basis': '全仓格均价与占格唯一解',
                'complete': True, 'low': value, 'high': value,
                'strict_low': value, 'strict_high': value}
    return estimate


def constrain_target(snapshot: dict[str, Any], target: int | None) -> int | None:
    """Apply the mathematical upper bound without raising a conservative bid target."""
    evidence = snapshot.get('cell_mean_evidence')
    if not evidence:
        return target
    if evidence['status'] == 'conflict':
        return None
    return min(target, evidence['high']) if target is not None else None
