from __future__ import annotations

import re
from typing import Any

from .reader import CANONICAL_CATEGORIES, QUALITY_ORDER, category_reveal_scope
from .role_clues import role_name


QUALITIES = frozenset(QUALITY_ORDER)


def yeshunguang_context(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """识别叶瞬光（品类揭示）并汇总已揭示品类、精确件数、已锁价品类与排除品质。"""
    if role_name(snapshot) != '叶瞬光':
        return None

    round_id = snapshot.get('round')
    valid_round = round_id if type(round_id) is int and round_id > 0 else 0
    items = (snapshot.get('board') or {}).get('items', [])

    observed_ranks: set[str] = set()
    for item in items:
        if item.get('quality') in QUALITIES:
            observed_ranks.add(item['quality'])

    highest: str | None = None
    absent: set[str] = set()
    confirmed_cat_revealed: set[str] = set()
    skill_categories: set[str] = set()
    cat_has_total: set[str] = set()
    cat_has_avg: set[str] = set()
    category_counts: dict[str, int] = {}

    for fact in snapshot.get('confirmed_clues', []):
        scope = fact.get('scope')
        metric = fact.get('metric')
        qualifier = fact.get('qualifier')
        value = fact.get('value')
        if scope == 'all' and metric == 'highest_quality' and type(value) is int and 1 <= value <= len(QUALITY_ORDER):
            highest = QUALITY_ORDER[value - 1]
        elif scope == 'category' and qualifier in CANONICAL_CATEGORIES:
            if metric == 'category_revealed' and value == 1:
                confirmed_cat_revealed.add(qualifier)
                if fact.get('source') == 'skill':
                    skill_categories.add(qualifier)
            elif metric == 'total_value':
                cat_has_total.add(qualifier)
            elif metric == 'avg_per_item':
                cat_has_avg.add(qualifier)
            elif metric == 'count' and type(value) is int and value >= 0:
                category_counts[qualifier] = value
        elif scope == 'rank' and qualifier in QUALITIES:
            if value == 0 and metric in {'count', 'total_cells', 'total_value'}:
                absent.add(qualifier)
            elif isinstance(value, (int, float)) and value > 0 and metric in {'count', 'total_cells', 'total_value'}:
                observed_ranks.add(qualifier)

    higher_ranks = set(QUALITY_ORDER[QUALITY_ORDER.index(highest) + 1:]) if highest else set()
    if highest in absent or observed_ranks & higher_ranks:
        highest = None
    if highest:
        absent.update(higher_ranks)

    priced_categories = cat_has_total | (cat_has_avg & category_counts.keys())

    return {
        'skill_categories': [c for c in CANONICAL_CATEGORIES if c in skill_categories],
        'categories_revealed': [c for c in CANONICAL_CATEGORIES if c in confirmed_cat_revealed],
        'categories_missing': [c for c in CANONICAL_CATEGORIES if c not in confirmed_cat_revealed],
        'category_counts': category_counts,
        'priced_categories': [c for c in CANONICAL_CATEGORIES if c in priced_categories],
        'highest_quality': highest,
        'excluded_ranks': [r for r in QUALITY_ORDER if r in absent and r not in observed_ranks],
        'keep_rounds': valid_round == 0 or valid_round < 3,
    }


def yeshunguang_category_gain(text: str, context: dict[str, Any]) -> tuple[float, str] | None:
    """计算线索卡对叶瞬光未覆盖品类的预期整类新增覆盖数。"""
    scope = category_reveal_scope(text)
    missing = context['categories_missing']
    if scope:
        new_categories = [name for name in missing if name in scope]
        if not new_categories:
            return 0.0, '该品类已由技能或线索整类揭示'
        if scope == CANONICAL_CATEGORIES:
            return float(len(new_categories)), '优先揭示全仓品类'
        return float(len(new_categories)), f"补齐{'、'.join(new_categories)}整类揭示"
    draw = re.match(r'^随机(?:选择|抽取)(\d+)种品类', text)
    if draw and re.search(r'(?:全部|所有)藏品', text):
        if not missing:
            return 0.0, '六类藏品均已整类揭示'
        count = min(int(draw[1]), len(CANONICAL_CATEGORIES))
        return count * len(missing) / len(CANONICAL_CATEGORIES), f'随机揭示{count}个整类，当前仍缺{len(missing)}类'
    return None


def yeshunguang_clue_priority(
    text: str,
    candidate: dict[str, Any] | None,
    base: int,
    context: dict[str, Any],
) -> tuple[int, str | None]:
    """结合叶瞬光「品类揭示」与全仓严格上下限估价模型对候选线索卡打分。"""
    if base == 0:
        return 0, '已有同类统计'

    revealed = set(context['categories_revealed'])
    missing = set(context['categories_missing'])
    priced = set(context['priced_categories'])
    cat_counts = context['category_counts']
    excluded_ranks = set(context['excluded_ranks'])
    highest = context['highest_quality']

    rank_match = re.search(r'([CBASZ])\s*级', text)
    rank = rank_match[1] if rank_match else None
    if rank in excluded_ranks and '最高' not in text:
        return 0, f'已确认没有{rank}级藏品'

    # 1. 全仓轮廓 / 全仓品质：直接让黑格确认为空格，极大压低严格上限
    if re.match(r'^(?:显示|揭示)(?:所有|全部)藏品的(?:轮廓|品质)[。.]?$', text):
        return 15, '全仓显形并确认黑格为空格，大幅压低上限'

    # 2. 数值与统计类候选线索
    if candidate:
        scope = candidate['scope']
        qualifier = candidate.get('qualifier')
        metric = candidate['metric']

        # 全仓定界神卡
        if scope == 'all':
            if metric == 'total_value':
                return 18, '直接锁定全仓总价值'
            if metric in {'avg_per_cell', 'total_cells', 'count', 'avg_per_item'}:
                return max(base + 4, 12), '补齐全仓公式，大幅收窄上下限'
            if metric == 'highest_quality':
                return (0, '最高品质已有确认') if highest else (11, '确认最高品质，排除Z级压低上限')

        # 品类统计：叶瞬光核心协同点（已揭示品类均价 × 已知件数 = 锁价；未揭示品类总价 = 锁未知区）
        if scope == 'category' and qualifier in CANONICAL_CATEGORIES:
            if qualifier in priced and metric in {'total_value', 'avg_per_item'}:
                return 0, f'{qualifier}价值已锁定'
            if metric == 'avg_per_item':
                if qualifier in cat_counts:
                    cnt = cat_counts[qualifier]
                    return max(base, 16 if cnt >= 5 else 14), f'与已知{qualifier}{cnt}件配对收窄总价'
                if qualifier in revealed:
                    return max(base, 7), f'{qualifier}已整类揭示，仍需核对总件数'
                return min(base, 5), f'{qualifier}尚未整类揭示，缺件数暂难直接锁价'
            if metric == 'total_value':
                if qualifier in missing:
                    return max(base, 13), f'直接锁定未揭示品类{qualifier}总价'
                return max(base, 12), f'直接锁定已揭示品类{qualifier}总价'
            return base, None

        # 品质统计：优先 S/Z 级（压低未知区上限的关键），降权孤立 C/B 级
        if scope == 'rank' and qualifier in QUALITIES:
            if qualifier in {'S', 'Z'}:
                bonus = 13 if metric in {'total_value', 'avg_per_item'} else 11
                return max(base + 3, bonus), f'补{qualifier}级统计，直接压低未知区上限'
            if qualifier == 'A':
                return max(base, 7 if metric in {'total_value', 'avg_per_item'} else 5), f'补A级{metric}缩小区间'
            return (1, f'孤立{qualifier}级统计对全仓上下限影响小') if base < 8 else (base, None)

        # 固定占格数均价
        if scope == 'item_size' and metric == 'avg_per_item':
            return max(base, 6), f'补{qualifier}格藏品均价用于跨维约束'

        # 单件极值数值线索
        if scope == 'extreme':
            if qualifier == 'highest_value' and metric == 'item_value':
                return 13, '锁定全仓单件价值天花板，压低严格上限'
            if qualifier == 'highest_quality' and metric == 'item_value':
                return 10, '核实最高品质藏品价值'
            return max(base, 5), '补极值藏品数值约束'

    # 3. 最高品质问答文本（parse_stat 含问号未转数字时的兜底）
    if '最高品质' in text and ('品质为' in text or '品质是' in text) and '藏品的最高品质' in text:
        return (0, '最高品质已有确认') if highest else (11, '确认最高品质，排除Z级压低上限')

    # 4. 单件极值揭示（最高价值 / 最高品质）
    if '最高价值' in text or '最高品质' in text:
        if '完整信息' in text or '价值为' in text:
            return 12, '核实高价值极值藏品精确单价'
        return max(base, 7), '定位最高价值/最高品质藏品'

    # 5. 指定品质轮廓揭示：S/Z 级高优先，C/B 级降权
    if rank and '轮廓' in text and '完整信息' not in text:
        if rank in {'S', 'Z'}:
            return max(base, 11), f'揭示全部{rank}级轮廓，大幅压低未知区上限'
        if rank == 'A':
            return max(base, 6), '揭示全部A级轮廓'
        return 1, f'{rank}级轮廓对全仓估价增益低'

    # 6. 随机 N 件抽检：完整信息保留中高分，少量普通样本降权省币
    sample = re.search(r'随机显示\s*(\d+)\s*件藏品', text)
    if sample:
        n = int(sample[1])
        if '完整信息' in text:
            return min(11, 6 + n), f'随机揭示{n}件完整信息，收窄单件区间'
        if n <= 2:
            return 1, '少量随机样本对全仓上下限收窄有限'
        if n >= 5 and ('品质' in text or '轮廓' in text):
            return max(base, 6), f'大样本({n}件)补充盘面覆盖'
        return min(base, 4), None

    return base, None
