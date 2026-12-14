from __future__ import annotations

import re
from typing import Any

from .reader import CANONICAL_CATEGORIES, QUALITY_ORDER, category_reveal_scope
from .role_clues import role_name


QUALITIES = frozenset(QUALITY_ORDER)


def role_context(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    if role_name(snapshot) != '雅':
        return None

    round_id = snapshot.get('round')
    scheduled = QUALITY_ORDER[:min(round_id, 3)] if type(round_id) is int and round_id > 0 else ''
    items = (snapshot.get('board') or {}).get('items', [])
    visible = {item.get('quality') for item in items if item.get('kind') == 'outline'}
    highest = None
    absent = set()
    revealed_categories = set()
    observed_ranks = {item.get('quality') for item in items}
    for fact in snapshot['confirmed_clues']:
        value = fact['value']
        if fact['scope'] == 'all' and fact['metric'] == 'highest_quality' and type(value) is int and 1 <= value <= len(QUALITY_ORDER):
            highest = QUALITY_ORDER[value - 1]
        rank = fact.get('qualifier')
        if fact['scope'] == 'category' and fact['metric'] == 'category_revealed' and value == 1:
            revealed_categories.add(rank)
        if fact['scope'] == 'rank' and rank in QUALITIES:
            if value == 0 and fact['metric'] in {'count', 'total_cells'}:
                absent.add(rank)
            elif value > 0 and fact['metric'] in {'count', 'total_cells', 'total_value'}:
                observed_ranks.add(rank)
    # 盘面或统计与最高品质结论冲突时，不据此排除更高品质。
    higher_ranks = set(QUALITY_ORDER[QUALITY_ORDER.index(highest) + 1:]) if highest else set()
    if highest in absent or observed_ranks & higher_ranks:
        highest = None
    if highest:
        absent.update(higher_ranks)

    return {'visible_skill_ranks': [rank for rank in scheduled if rank in visible],
            'future_skill_ranks': list(QUALITY_ORDER[len(scheduled):3]) if round_id else [],
            'highest_quality': highest,
            'excluded_ranks': [rank for rank in QUALITY_ORDER if rank in absent and rank not in observed_ranks],
            'categories_revealed': [name for name in CANONICAL_CATEGORIES if name in revealed_categories],
            'categories_missing': [name for name in CANONICAL_CATEGORIES if name not in revealed_categories],
            'keep_rounds': type(round_id) is not int or round_id < 3}


def category_clue_gain(text: str, context: dict[str, Any]) -> tuple[float, str] | None:
    scope = category_reveal_scope(text)
    missing = context['categories_missing']
    if scope:
        new_categories = [name for name in missing if name in scope]
        if not new_categories:
            return 0.0, '这些品类已整类揭示'
        if scope == CANONICAL_CATEGORIES:
            return float(len(new_categories)), '优先揭示全仓品类'
        return float(len(new_categories)), f"补齐{'、'.join(new_categories)}品类"
    draw = re.match(r'^随机(?:选择|抽取)(\d+)种品类', text)
    if draw and re.search(r'(?:全部|所有)藏品', text):
        if not missing:
            return 0.0, '六类藏品均已整类揭示'
        count = min(int(draw[1]), len(CANONICAL_CATEGORIES))
        return count * len(missing) / len(CANONICAL_CATEGORIES), f'随机揭示{count}个整类，当前仍缺{len(missing)}类'
    return None


def clue_priority(text: str, candidate: dict[str, Any] | None, base: int,
                  context: dict[str, Any]) -> tuple[int, str | None]:
    if base == 0:
        return 0, '已有同类统计'
    rank_match = re.search(r'([CBASZ])\s*级', text)
    rank = rank_match[1] if rank_match else None
    if rank in context['excluded_ranks'] and '最高' not in text:
        return 0, f'已确认没有{rank}级藏品'

    if not context['categories_missing'] and '品类' in text and not any(
        word in text for word in ('轮廓', '品质', '完整信息', '价值')
    ):
        return 0, '全仓品类已揭示'

    if candidate:
        scope, metric = candidate['scope'], candidate['metric']
        if rank in context['visible_skill_ranks'] and metric in {'count', 'total_cells'} and base < 8:
            return 1, f'{rank}级已有可见轮廓，单独补件数或格数优先级低'
        if scope == 'all' and metric in {'total_value', 'avg_per_cell', 'avg_per_item', 'total_cells', 'count'}:
            return base + 2, '优先补全仓估价'
        if rank in {'S', 'Z'}:
            bonus = 3 if metric == 'total_value' else 2
            return base + bonus, f'补{rank}级价值或估价所需的数量信息'
        if rank in context['visible_skill_ranks'] and metric in {'total_value', 'avg_per_item', 'avg_per_cell'}:
            return base + 1, f'补已揭示{rank}级的价格'
        return base, None

    highest = context['highest_quality']
    if '最高品质' in text and ('品质为' in text or '品质是' in text) and '藏品的最高品质' in text:
        return (0, '最高品质已有确认') if highest else (9, '确认最高品质，判断有无S/Z级')
    if '最高价值' in text or '最高品质' in text:
        if '完整信息' in text or '价值为' in text:
            return 11, '优先核实高价值藏品'
        if '最高品质' in text and highest in context['visible_skill_ranks'] and '轮廓' in text and '品类' not in text:
            return 0, '最高品质的轮廓已由技能揭示'
        return max(base, 7), '定位可能的高品质或高价值藏品'

    if rank and any(word in text for word in ('轮廓', '品质')) and not any(word in text for word in ('品类', '完整信息')):
        if rank in context['visible_skill_ranks']:
            return 0, f'{rank}级的轮廓和品质已由技能揭示'
        if rank in context['future_skill_ranks']:
            return 1, f'{rank}级将在后续回合由技能揭示'
        if rank in {'S', 'Z'}:
            return max(base, 8), f'技能不会揭示{rank}级轮廓'

    sample = re.search(r'随机显示\s*(\d+)\s*件藏品', text)
    if sample and '品类' in text and context['categories_missing']:
        return base + 2, '补充样本的品类信息'
    if sample and int(sample[1]) <= 2 and '品类' not in text and '完整信息' not in text and context['visible_skill_ranks']:
        return max(1, base - 2), '随机样本较少，与技能已揭示的范围可能重叠'
    return base, None
