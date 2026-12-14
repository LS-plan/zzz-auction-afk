from __future__ import annotations

import json
from collections import defaultdict
from functools import lru_cache
from math import ceil, floor
from pathlib import Path
from statistics import fmean, quantiles
from typing import Any

import numpy as np

try:
    from scipy.optimize import linprog
except Exception:  # pragma: no cover - optional fallback when scipy is absent
    linprog = None

from .reader import CANONICAL_CATEGORIES, QUALITY_ORDER
from .role_clues import role_name


CATALOG_PATH = Path(__file__).with_name('assets') / 'auction-catalog.json'
QUALITIES = tuple(QUALITY_ORDER)
CATEGORIES = tuple(CANONICAL_CATEGORIES)
DEFAULT_ROWS, DEFAULT_COLS = 10, 12
GAP_REVEAL_RATIO_THRESHOLD = 0.70


@lru_cache(maxsize=1)
def catalog_items() -> tuple[dict[str, Any], ...]:
    try:
        items = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))['items']
    except (OSError, ValueError, KeyError):
        return ()
    normalized = []
    for item in items:
        width, height = int(item['width']), int(item['height'])
        normalized.append({
            'id': item.get('id'),
            'name': item.get('name'),
            'category': item['category'],
            'quality': item['quality'],
            'width': width,
            'height': height,
            # 图鉴保存原始横纵方向，未核实朝向的盘面轮廓按两条边筛候选。
            'size': tuple(sorted((width, height))),
            'cells': width * height,
            'value': int(item['value']),
        })
    return tuple(normalized)


@lru_cache(maxsize=1)
def catalog_sizes() -> tuple[tuple[int, int], ...]:
    return tuple(sorted({item['size'] for item in catalog_items()}))


@lru_cache(maxsize=1)
def price_index() -> tuple[dict[tuple[str | None, str, tuple[int, int]], tuple[int, float, int]],
                           dict[str, tuple[float, float]]]:
    items = catalog_items()
    if not items:
        return {}, {}
    values: dict[tuple[str | None, str, tuple[int, int]], list[int]] = defaultdict(list)
    cell_prices: dict[str, list[float]] = defaultdict(list)
    for item in items:
        category, quality, size, value = item['category'], item['quality'], item['size'], item['value']
        values[(category, quality, size)].append(value)
        values[(None, quality, size)].append(value)
        cell_prices[quality].append(value / item['cells'])
    return ({key: (min(prices), mean_without_high_outliers(prices), max(prices)) for key, prices in values.items()},
            {key: (mean_without_high_outliers(prices), max(prices)) for key, prices in cell_prices.items()})


def mean_without_high_outliers(prices: list[int] | list[float]) -> float:
    """只剔除高端异常价；少于四个候选时保留原样本。"""
    if not prices:
        return 0.0
    if len(prices) < 4:
        return fmean(prices)
    q1, _, q3 = quantiles(prices, n=4, method='inclusive')
    upper_fence = q3 + 1.5 * (q3 - q1)
    kept = [price for price in prices if price <= upper_fence]
    return fmean(kept) if kept else fmean(prices)


def occupied_cells(item: dict[str, Any]) -> set[tuple[int, int]]:
    top, left = item['row'], item['col']
    return {(r, c) for r in range(top, top + (item.get('height') or 1))
            for c in range(left, left + (item.get('width') or 1))}


def miyabi_gaps(snapshot: dict[str, Any]) -> list[list[int]]:
    """找下方还有已见藏品、且横纵都被已见轮廓夹住的无信息格。"""
    context = snapshot.get('miyabi') or {}
    if set(context.get('visible_skill_ranks', [])) != {'A', 'B', 'C'}:
        return []
    if {'S', 'Z'} <= set(context['excluded_ranks']):
        return []
    board = snapshot.get('board') or {}
    outlines = set()
    occupied = {tuple(cell) for cell in board.get('visible_cells', [])}
    occupied.update(tuple(cell) for cell in board.get('occluded_cells', []))
    for item in board.get('items', []):
        cells = occupied_cells(item)
        occupied.update(cells)
        if item.get('kind') == 'outline':
            outlines.update(cells)
    last_row = max((r for r, _ in outlines), default=0)
    columns = board.get('columns', 0)
    result = []
    for r in range(2, last_row):
        for c in range(2, columns):
            if (r, c) in occupied:
                continue
            if (any((r, k) in outlines for k in range(1, c))
                    and any((r, k) in outlines for k in range(c + 1, columns + 1))
                    and any((k, c) in outlines for k in range(1, r))
                    and any((k, c) in outlines for k in range(r + 1, last_row + 1))):
                result.append([r, c])
    return result


def role_valuation_constraints(snapshot: dict[str, Any]) -> dict[str, Any]:
    """统一汇总所有已触发角色被动与已确认线索带来的全局排除和覆盖约束。"""
    name = role_name(snapshot)
    round_id = snapshot.get('round')
    board = snapshot.get('board') or {}
    board_items = board.get('items') or []
    facts = snapshot.get('confirmed_clues') or []

    observed_ranks = {item.get('quality') for item in board_items if item.get('quality') in QUALITIES}
    visible_outline_ranks = {
        item.get('quality') for item in board_items
        if item.get('kind') == 'outline' and item.get('quality') in QUALITIES
    }

    highest_quality: str | None = None
    absent_ranks: set[str] = set()
    revealed_categories: set[str] = set()
    revealed_outline_ranks: set[str] = set()
    all_outlines_revealed = False
    all_qualities_revealed = False
    max_item_value: int | None = None
    extreme_facts: dict[tuple[str, str], int] = {}

    for fact in facts:
        scope = fact.get('scope')
        metric = fact.get('metric')
        qualifier = fact.get('qualifier')
        value = fact.get('value')
        if scope == 'all':
            if metric == 'highest_quality' and type(value) is int and 1 <= value <= len(QUALITIES):
                highest_quality = QUALITIES[value - 1]
            elif metric == 'outline_revealed' and value == 1:
                all_outlines_revealed = True
            elif metric == 'quality_revealed' and value == 1:
                all_qualities_revealed = True
        elif scope == 'rank' and qualifier in QUALITIES:
            if metric in {'count', 'total_cells', 'total_value'}:
                if value == 0:
                    absent_ranks.add(qualifier)
                elif isinstance(value, (int, float)) and value > 0:
                    observed_ranks.add(qualifier)
            elif metric == 'outline_revealed' and value == 1:
                revealed_outline_ranks.add(qualifier)
        elif scope == 'category' and qualifier in CATEGORIES:
            if metric == 'category_revealed' and value == 1:
                revealed_categories.add(qualifier)
        elif scope == 'extreme' and qualifier and metric and type(value) is int and value > 0:
            extreme_facts[(qualifier, metric)] = value
            if qualifier == 'highest_value' and metric == 'item_value':
                max_item_value = value if max_item_value is None else min(max_item_value, value)

    # 最高品质与盘面/数值冲突时不据此排除更高品质
    if highest_quality is not None:
        higher = set(QUALITIES[QUALITIES.index(highest_quality) + 1:])
        if highest_quality in absent_ranks or (observed_ranks & higher):
            highest_quality = None
        else:
            absent_ranks.update(higher)

    # 角色被动仅在已触发且盘面已进入局内时生效，绝不预支未来回合
    active_role_notes: list[str] = []
    valid_round = round_id if type(round_id) is int and round_id >= 1 else 0
    has_board_evidence = bool(board_items) or bool(board.get('visible_cells'))

    # 雅（逐级揭示）：第 1/2/3 回合依次揭示所有 C/B/A 级品质与轮廓
    if name == '雅':
        miyabi_ctx = snapshot.get('miyabi') or {}
        if miyabi_ctx.get('visible_skill_ranks'):
            for r in miyabi_ctx['visible_skill_ranks']:
                if r in QUALITIES:
                    revealed_outline_ranks.add(r)
        elif valid_round >= 1 and has_board_evidence:
            for idx, r in enumerate(('C', 'B', 'A'), 1):
                if valid_round > idx or (valid_round == idx and (r in visible_outline_ranks or r in absent_ranks)):
                    revealed_outline_ranks.add(r)
        if revealed_outline_ranks & {'C', 'B', 'A'}:
            active_role_notes.append(f"雅排除未知{''.join(r for r in 'CBA' if r in revealed_outline_ranks)}级")

    # 南宫羽（贵重检测）：第 1 回合开场揭示珠宝饰品与收藏纪念全部轮廓
    if name == '南宫羽' and valid_round >= 1 and has_board_evidence:
        revealed_categories.update(('珠宝饰品', '收藏纪念'))
        active_role_notes.append('南宫羽已揭示珠宝饰品/收藏纪念轮廓')

    # 艾莲（收藏揭示）：第 2 回合起显示收藏纪念全部轮廓，第 3 回合显示品质和品类
    if name == '艾莲' and valid_round >= 2 and has_board_evidence:
        revealed_categories.add('收藏纪念')
        active_role_notes.append('艾莲已揭示收藏纪念全类轮廓')

    # 第4回合开始即生效；该回合稍后发起抢拍不撤销已显示的品质。
    if name == '蕾米埃尔' and valid_round == 4 and has_board_evidence:
        all_qualities_revealed = True
        active_role_notes.append('蕾米埃尔第4回合品质全显')

    # 叶瞬光（品类揭示）：第 1/2/3 回合各整类揭示 1 个品类（轮廓+品质+品类）；
    # 将上下文已确认的 skill_categories 纳入 revealed_categories，排除未知黑格中的已全显品类。
    if name == '叶瞬光':
        ysg_ctx = snapshot.get('yeshunguang') or {}
        for cat in ysg_ctx.get('skill_categories') or ():
            if cat in CATEGORIES:
                revealed_categories.add(cat)
        if revealed_categories:
            active_role_notes.append(f"叶瞬光已覆盖{len(revealed_categories)}类")
    elif name == '妮可' and revealed_categories:
        active_role_notes.append(f"妮可已覆盖{len(revealed_categories)}类")

    # 卡芙卡（Z级检测）：第 1 回合获取 Z 级件数，若为 0 已进入 absent_ranks
    if name == '卡芙卡' and 'Z' in absent_ranks:
        active_role_notes.append('卡芙卡确认无Z级')

    # 全局排除品质（全仓均不可出现）vs 未知黑格排除品质（仅排除尚未在盘面显形的未知区）
    global_excluded_ranks = {r for r in QUALITIES if r in absent_ranks and r not in observed_ranks}
    unknown_excluded_ranks = global_excluded_ranks | revealed_outline_ranks
    black_cells_are_empty = all_outlines_revealed or all_qualities_revealed

    # 推导本场最高品质的合法候选集合：若已有明确最高品质则为单元素；否则至少 >= 盘面/线索已观察到的最高品质
    if highest_quality in QUALITIES:
        hq_candidates = [highest_quality]
    else:
        min_obs_idx = max((QUALITIES.index(r) for r in observed_ranks if r in QUALITIES), default=0)
        hq_candidates = [r for r in QUALITIES[min_obs_idx:] if r not in global_excluded_ranks]

    return {
        'highest_quality': highest_quality,
        'highest_quality_candidates': hq_candidates,
        'global_excluded_ranks': sorted(global_excluded_ranks),
        'unknown_excluded_ranks': sorted(unknown_excluded_ranks),
        'revealed_outline_ranks': sorted(revealed_outline_ranks),
        'revealed_categories': sorted(revealed_categories),
        'all_outlines_revealed': all_outlines_revealed,
        'all_qualities_revealed': all_qualities_revealed,
        'black_cells_are_empty': black_cells_are_empty,
        'max_item_value': max_item_value,
        'extreme_facts': extreme_facts,
        'role_notes': active_role_notes,
    }


def classify_black_cells(board: dict[str, Any], *, black_cells_are_empty: bool) -> dict[str, Any]:
    """将黑格按几何位置分为内部必占间隙与下边缘待定留白。"""
    rows = int(board.get('rows') or DEFAULT_ROWS)
    cols = int(board.get('columns') or DEFAULT_COLS)
    items = board.get('items') or []
    visible = {tuple(cell) for cell in board.get('visible_cells', [])}
    occluded = {tuple(cell) for cell in board.get('occluded_cells', [])}

    confirmed_cells = set(visible)
    for item in items:
        confirmed_cells.update(occupied_cells(item))

    if black_cells_are_empty or not confirmed_cells:
        all_black = [
            (r, c) for r in range(1, rows + 1) for c in range(1, cols + 1)
            if (r, c) not in confirmed_cells and (r, c) not in occluded
        ]
        return {
            'rows': rows,
            'cols': cols,
            'must_occupied': [],
            'edge_black': [] if black_cells_are_empty else all_black,
            'confirmed_empty': all_black if black_cells_are_empty else [],
            'occluded_must_occupied': [],
        }

    must_occupied: list[tuple[int, int]] = []
    edge_black: list[tuple[int, int]] = []
    occluded_must: list[tuple[int, int]] = []

    for r in range(1, rows + 1):
        for c in range(1, cols + 1):
            if (r, c) in confirmed_cells:
                continue
            has_below = any((rr, c) in confirmed_cells for rr in range(r + 1, rows + 1))
            has_left = any((r, cc) in confirmed_cells for cc in range(1, c))
            has_right = any((r, cc) in confirmed_cells for cc in range(c + 1, cols + 1))
            is_gap = has_below or (has_left and has_right)
            if (r, c) in occluded:
                if is_gap or has_right:
                    occluded_must.append((r, c))
            elif is_gap:
                must_occupied.append((r, c))
            else:
                edge_black.append((r, c))

    return {
        'rows': rows,
        'cols': cols,
        'must_occupied': must_occupied,
        'edge_black': edge_black,
        'confirmed_empty': [],
        'occluded_must_occupied': occluded_must,
    }


def anchor_allowed_sizes(
    row: int,
    col: int,
    other_occupied: set[tuple[int, int]],
    rows: int,
    cols: int,
) -> set[tuple[int, int]]:
    """枚举覆盖虚线锚点 (row, col) 且不与其他已占用格冲突的合法图鉴尺寸。"""
    allowed: set[tuple[int, int]] = set()
    for s_h, s_w in catalog_sizes():
        orientations = {(s_h, s_w), (s_w, s_h)}
        found = False
        for h, w in orientations:
            r_min = max(1, row - h + 1)
            r_max = min(row, rows - h + 1)
            c_min = max(1, col - w + 1)
            c_max = min(col, cols - w + 1)
            for top in range(r_min, r_max + 1):
                for left in range(c_min, c_max + 1):
                    conflict = False
                    for rr in range(top, top + h):
                        for cc in range(left, left + w):
                            if (rr, cc) != (row, col) and (rr, cc) in other_occupied:
                                conflict = True
                                break
                        if conflict:
                            break
                    if not conflict:
                        found = True
                        break
                if found:
                    break
            if found:
                break
        if found:
            allowed.add((s_h, s_w))
    return allowed


def _item_candidates(
    item: dict[str, Any],
    all_catalog: tuple[dict[str, Any], ...],
    constraints: dict[str, Any],
    other_occupied: set[tuple[int, int]],
    rows: int,
    cols: int,
) -> list[dict[str, Any]]:
    """为盘面上单件已定位藏品筛选满足所有正向属性、排除法与几何限制的图鉴候选。"""
    kind = item.get('kind')
    quality = item.get('quality')
    category = item.get('category')
    width, height = item.get('width'), item.get('height')
    max_val = constraints['max_item_value']

    # 详情面板读到的价格可约束候选；纯外观识别另存 visual_match。
    detail_prices = item.get('detail_prices')
    if detail_prices and kind == 'outline' and width and height:
        size = tuple(sorted((width, height)))
        cells = width * height
        q = quality or 'S'
        c = category or '未知'
        filtered = [int(p) for p in detail_prices if max_val is None or int(p) <= max_val] or [int(p) for p in detail_prices]
        return [{'quality': q, 'category': c, 'size': size, 'cells': cells, 'value': p} for p in filtered]

    excluded_ranks = set(constraints['global_excluded_ranks'])
    if quality is None:
        excluded_ranks |= set(constraints['revealed_outline_ranks'])
    allowed_sizes: set[tuple[int, int]] | None = None
    if kind == 'outline' and width and height:
        allowed_sizes = {tuple(sorted((width, height)))}
    elif kind == 'anchor':
        allowed_sizes = anchor_allowed_sizes(item['row'], item['col'], other_occupied, rows, cols)
    else:
        return []

    def _filter(use_rank_excl: bool, use_max_val: bool) -> list[dict[str, Any]]:
        out = []
        for entry in all_catalog:
            if allowed_sizes is not None and entry['size'] not in allowed_sizes:
                continue
            if quality is not None:
                if entry['quality'] != quality:
                    continue
            elif use_rank_excl and entry['quality'] in excluded_ranks:
                continue
            # 已定位轮廓的品类图标可能读不出，允许它解释整类已揭示的件数。
            if category is not None and entry['category'] != category:
                continue
            if use_max_val and max_val is not None and entry['value'] > max_val:
                continue
            out.append(entry)
        return out

    # 逐级放宽排除项兜底，防止局部识别抖动导致候选集为空
    for args in ((True, True), (False, True), (False, False)):
        candidates = _filter(*args)
        if candidates:
            return candidates
    return []


def _fact_error(fact: dict[str, Any]) -> float:
    if 'error' in fact and fact['error'] is not None:
        return float(fact['error'])
    if fact.get('metric') in {'avg_per_item', 'avg_per_cell'}:
        val = fact.get('value')
        return 0.005 if isinstance(val, float) and not val.is_integer() else 0.5
    return 0.0


def _solve_bounds_lp(
    seen_buckets_list: list[list[dict[str, Any]]],
    unknown_buckets: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    constraints: dict[str, Any],
    min_total_cells: int,
    max_total_cells: int,
    *,
    strict_facts: bool = True,
) -> tuple[int, int] | None:
    """使用线性规划联合求解严格全仓上下限 [V_min, V_max]。"""
    if linprog is None:
        return None

    # 变量布局：
    # 1) 对每个已见藏品 i 的每个合法桶 k：权重 w_{i,k} ∈ [0, 1] 与价值 v_{i,k} >= 0
    # 2) 对每个未知区桶 b：件数 n_b >= 0 与总价 x_b >= 0
    seen_meta: list[tuple[int, int, dict[str, Any]]] = []  # (w_idx, v_idx, bucket)
    seen_item_w_indices: list[list[int]] = []
    var_count = 0

    for item_buckets in seen_buckets_list:
        w_indices = []
        for b in item_buckets:
            w_idx = var_count
            v_idx = var_count + 1
            var_count += 2
            seen_meta.append((w_idx, v_idx, b))
            w_indices.append(w_idx)
        seen_item_w_indices.append(w_indices)

    unk_meta: list[tuple[int, int, dict[str, Any]]] = []  # (n_idx, x_idx, bucket)
    for b in unknown_buckets:
        n_idx = var_count
        x_idx = var_count + 1
        var_count += 2
        unk_meta.append((n_idx, x_idx, b))

    if var_count == 0:
        return None

    A_ub_rows: list[np.ndarray] = []
    b_ub_vals: list[float] = []
    A_eq_rows: list[np.ndarray] = []
    b_eq_vals: list[float] = []

    def add_ub(coeffs: dict[int, float], rhs: float) -> None:
        row = np.zeros(var_count, dtype=np.float64)
        for idx, val in coeffs.items():
            row[idx] += val
        A_ub_rows.append(row)
        b_ub_vals.append(float(rhs))

    def add_eq(coeffs: dict[int, float], rhs: float) -> None:
        row = np.zeros(var_count, dtype=np.float64)
        for idx, val in coeffs.items():
            row[idx] += val
        A_eq_rows.append(row)
        b_eq_vals.append(float(rhs))

    # 每个已见藏品权重之和 = 1
    for w_indices in seen_item_w_indices:
        add_eq({idx: 1.0 for idx in w_indices}, 1.0)

    # 每个桶的价值上下界：v_min * w <= v <= v_max * w（未知桶同）
    for w_idx, v_idx, b in seen_meta:
        add_ub({w_idx: float(b['min']), v_idx: -1.0}, 0.0)
        add_ub({w_idx: -float(b['max']), v_idx: 1.0}, 0.0)
    for n_idx, x_idx, b in unk_meta:
        add_ub({n_idx: float(b['min']), x_idx: -1.0}, 0.0)
        add_ub({n_idx: -float(b['max']), x_idx: 1.0}, 0.0)

    def group_exprs(scope: str, qualifier: Any) -> tuple[dict[int, float], dict[int, float], dict[int, float]]:
        cnt_c: dict[int, float] = {}
        cell_c: dict[int, float] = {}
        val_c: dict[int, float] = {}

        def matches(b: dict[str, Any]) -> bool:
            if scope == 'all':
                return True
            if scope == 'rank':
                return b['quality'] == qualifier
            if scope == 'category':
                return b['category'] == qualifier
            if scope == 'item_size':
                return b['cells'] == qualifier
            return False

        for w_idx, v_idx, b in seen_meta:
            if matches(b):
                cnt_c[w_idx] = 1.0
                cell_c[w_idx] = float(b['cells'])
                val_c[v_idx] = 1.0
        for n_idx, x_idx, b in unk_meta:
            if matches(b):
                cnt_c[n_idx] = 1.0
                cell_c[n_idx] = float(b['cells'])
                val_c[x_idx] = 1.0
        return cnt_c, cell_c, val_c

    # 盘面总占格几何界
    _, all_cells_c, all_val_c = group_exprs('all', None)
    add_ub({idx: -val for idx, val in all_cells_c.items()}, -float(min_total_cells))
    add_ub(all_cells_c, float(max_total_cells))

    # The occupied area already bounds the item count. Historical maxima from
    # any venue cannot be used as limits on what this particular box contains.

    if strict_facts:
        # 最高品质至少 1 件
        hq = constraints.get('highest_quality')
        if hq in QUALITIES:
            hq_cnt, _, _ = group_exprs('rank', hq)
            if hq_cnt:
                add_ub({idx: -val for idx, val in hq_cnt.items()}, -1.0)

        # 数值与极值线索约束
        for fact in facts:
            scope = fact.get('scope')
            metric = fact.get('metric')
            qualifier = fact.get('qualifier')
            value = fact.get('value')
            if value is None or metric in {'highest_quality', 'category_revealed', 'outline_revealed', 'quality_revealed'}:
                continue
            err = _fact_error(fact)
            if scope in {'all', 'rank', 'category', 'item_size'}:
                cnt_c, cell_c, val_c = group_exprs(scope, qualifier)
                if metric == 'count':
                    if err > 0:
                        add_ub(cnt_c, float(value) + err)
                        add_ub({i: -v for i, v in cnt_c.items()}, -(float(value) - err))
                    else:
                        add_eq(cnt_c, float(value))
                elif metric == 'total_cells':
                    if err > 0:
                        add_ub(cell_c, float(value) + err)
                        add_ub({i: -v for i, v in cell_c.items()}, -(float(value) - err))
                    else:
                        add_eq(cell_c, float(value))
                elif metric == 'total_value':
                    if err > 0:
                        add_ub(val_c, float(value) + err)
                        add_ub({i: -v for i, v in val_c.items()}, -(float(value) - err))
                    else:
                        add_eq(val_c, float(value))
                elif metric == 'avg_per_item':
                    # N * (p - err) <= V <= N * (p + err)
                    low_p = max(0.0, float(value) - err)
                    high_p = float(value) + err
                    c_low = {i: low_p * v for i, v in cnt_c.items()}
                    for i, v in val_c.items():
                        c_low[i] = c_low.get(i, 0.0) - v
                    add_ub(c_low, 0.0)
                    c_high = {i: -high_p * v for i, v in cnt_c.items()}
                    for i, v in val_c.items():
                        c_high[i] = c_high.get(i, 0.0) + v
                    add_ub(c_high, 0.0)
                elif metric == 'avg_per_cell':
                    # T * (p - err) <= V <= T * (p + err)
                    low_p = max(0.0, float(value) - err)
                    high_p = float(value) + err
                    c_low = {i: low_p * v for i, v in cell_c.items()}
                    for i, v in val_c.items():
                        c_low[i] = c_low.get(i, 0.0) - v
                    add_ub(c_low, 0.0)
                    c_high = {i: -high_p * v for i, v in cell_c.items()}
                    for i, v in val_c.items():
                        c_high[i] = c_high.get(i, 0.0) + v
                    add_ub(c_high, 0.0)
            elif scope == 'extreme':
                hq_cands = set(constraints.get('highest_quality_candidates') or QUALITIES)
                if metric == 'item_value':
                    if qualifier == 'highest_quality' and hq_cands:
                        hq_val: dict[int, float] = {}
                        for r_name in hq_cands:
                            _, _, rv = group_exprs('rank', r_name)
                            for i, v in rv.items():
                                hq_val[i] = hq_val.get(i, 0.0) + v
                        if hq_val:
                            add_ub({i: -v for i, v in hq_val.items()}, -float(value))
                    elif all_val_c:
                        add_ub({i: -v for i, v in all_val_c.items()}, -float(value))
                elif metric == 'item_cells' and qualifier == 'highest_quality' and hq_cands:
                    # 强制至少存在 1 件「品质 >= 已观察最高品质」且「占格数 == value」的藏品
                    match_cnt: dict[int, float] = {}
                    for w_idx, _, b in seen_meta:
                        if b['quality'] in hq_cands and b['cells'] == int(value):
                            match_cnt[w_idx] = 1.0
                    for n_idx, _, b in unk_meta:
                        if b['quality'] in hq_cands and b['cells'] == int(value):
                            match_cnt[n_idx] = 1.0
                    if match_cnt:
                        add_ub({i: -v for i, v in match_cnt.items()}, -1.0)

    obj_min = np.zeros(var_count, dtype=np.float64)
    for idx, val in all_val_c.items():
        obj_min[idx] = val

    A_ub = np.vstack(A_ub_rows) if A_ub_rows else None
    b_ub = np.array(b_ub_vals, dtype=np.float64) if b_ub_vals else None
    A_eq = np.vstack(A_eq_rows) if A_eq_rows else None
    b_eq = np.array(b_eq_vals, dtype=np.float64) if b_eq_vals else None
    bounds = [(0.0, None)] * var_count

    res_min = linprog(obj_min, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq, bounds=bounds, method='highs')
    if not res_min.success or res_min.fun is None:
        return None
    res_max = linprog(-obj_min, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq, bounds=bounds, method='highs')
    if not res_max.success or res_max.fun is None:
        return None

    low_val = max(0, floor(res_min.fun + 1e-6))
    high_val = max(low_val, ceil(-res_max.fun - 1e-6))
    return low_val, high_val


def _fallback_bounds(
    seen_buckets_list: list[list[dict[str, Any]]],
    unknown_buckets: list[dict[str, Any]],
    min_total_cells: int,
    max_total_cells: int,
) -> tuple[int, int]:
    """无 scipy 或线索冲突时的纯 Python 保守安全上下限。"""
    seen_low = sum(min(b['min'] for b in item_b) for item_b in seen_buckets_list)
    seen_high = sum(max(b['max'] for b in item_b) for item_b in seen_buckets_list)
    seen_min_cells = sum(min(b['cells'] for b in item_b) for item_b in seen_buckets_list)
    seen_max_cells = sum(max(b['cells'] for b in item_b) for item_b in seen_buckets_list)

    rem_min_cells = max(0, min_total_cells - seen_max_cells)
    rem_max_cells = max(0, max_total_cells - seen_min_cells)
    if not unknown_buckets or rem_max_cells == 0:
        return seen_low, max(seen_low, seen_high)

    min_per_cell = min(b['min'] / b['cells'] for b in unknown_buckets)
    max_per_cell = max(b['max'] / b['cells'] for b in unknown_buckets)
    low_val = max(0, floor(seen_low + rem_min_cells * min_per_cell))
    high_val = max(low_val, ceil(seen_high + rem_max_cells * max_per_cell))
    return low_val, high_val


def _estimate_mean(
    seen_items_info: list[dict[str, Any]],
    unknown_catalog: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    constraints: dict[str, Any],
    min_total_cells: int,
    max_total_cells: int,
    must_black_count: int,
    consider_gap_black: bool,
    need_unknown_hq_cells: bool,
    hq_cells_req: int | None,
    strict_low: int,
    strict_high: int,
) -> tuple[int, int, str | None]:
    """在严格上下限内估算期望均值，保持与 [strict_low, strict_high] 完全一致的统计口径。"""
    if strict_low == strict_high:
        return strict_low, 0, None

    fact_map = {(f['scope'], f.get('qualifier'), f['metric']): f for f in facts}
    if ('all', None, 'total_value') in fact_map:
        val = int(fact_map[('all', None, 'total_value')]['value'])
        return min(strict_high, max(strict_low, val)), 0, None

    # 1. 已见藏品均值之和
    seen_mean = sum(info['mean'] for info in seen_items_info)
    seen_cells = sum(info['expected_cells'] for info in seen_items_info)
    seen_cells_by_rank: dict[str, int] = defaultdict(int)
    seen_count_by_rank: dict[str, int] = defaultdict(int)
    for info in seen_items_info:
        q = info.get('quality')
        if q in QUALITIES:
            seen_cells_by_rank[q] += info['expected_cells']
            seen_count_by_rank[q] += 1

    # 若有全仓格均价或全仓单件均价，优先直接锚定
    if ('all', None, 'total_cells') in fact_map and ('all', None, 'avg_per_cell') in fact_map:
        raw = int(fact_map[('all', None, 'total_cells')]['value']) * float(fact_map[('all', None, 'avg_per_cell')]['value'])
        return min(strict_high, max(strict_low, round(raw))), 0, None
    if ('all', None, 'count') in fact_map and ('all', None, 'avg_per_item') in fact_map:
        raw = int(fact_map[('all', None, 'count')]['value']) * float(fact_map[('all', None, 'avg_per_item')]['value'])
        return min(strict_high, max(strict_low, round(raw))), 0, None

    if not unknown_catalog:
        return min(strict_high, max(strict_low, round(seen_mean))), 0, None

    # 未知池按品质计算单格均值与单件均值
    by_rank_cell_rates: dict[str, list[float]] = defaultdict(list)
    by_rank_item_vals: dict[str, list[int]] = defaultdict(list)
    for entry in unknown_catalog:
        by_rank_cell_rates[entry['quality']].append(entry['value'] / entry['cells'])
        by_rank_item_vals[entry['quality']].append(entry['value'])
    unk_cell_mean = {r: mean_without_high_outliers(vals) for r, vals in by_rank_cell_rates.items()}
    unk_item_mean = {r: mean_without_high_outliers(vals) for r, vals in by_rank_item_vals.items()}

    # 2. 按明确线索（rank:total_cells / rank:count / 极值6格）精确累加未显形藏品均值
    rem_value = 0.0
    allocated_cells = 0
    allocated_ranks: set[str] = set()
    for r in QUALITIES:
        f_cells = fact_map.get(('rank', r, 'total_cells'))
        f_cnt = fact_map.get(('rank', r, 'count'))
        f_avg = fact_map.get(('rank', r, 'avg_per_item'))
        if f_cnt is not None and r in unk_item_mean:
            r_rem_cnt = max(0, int(f_cnt['value']) - seen_count_by_rank[r])
            if r_rem_cnt > 0:
                per_item = float(f_avg['value']) if f_avg is not None else unk_item_mean[r]
                rem_value += r_rem_cnt * per_item
                allocated_cells += r_rem_cnt * 2
            allocated_ranks.add(r)
        elif f_cells is not None and r in unk_cell_mean:
            r_rem_cells = max(0, int(f_cells['value']) - seen_cells_by_rank[r])
            if r_rem_cells > 0:
                rem_value += r_rem_cells * unk_cell_mean[r]
                allocated_cells += r_rem_cells
            allocated_ranks.add(r)

    if need_unknown_hq_cells and hq_cells_req:
        hq_cands = set(constraints.get('highest_quality_candidates') or QUALITIES)
        hq_vals = [e['value'] for e in unknown_catalog if e['quality'] in hq_cands and e['cells'] == hq_cells_req]
        if hq_vals and allocated_cells == 0:
            rem_value += mean_without_high_outliers(hq_vals)
            allocated_cells += hq_cells_req

    # 3. 仅在「揭露比例 > 70%（考虑缝隙黑格）」或「有全仓总占格线索」时，才为剩余黑格补均值
    assumed_grade: str | None = None
    if ('all', None, 'total_cells') in fact_map:
        target_rem_cells = max(0, int(fact_map[('all', None, 'total_cells')]['value']) - seen_cells)
    elif consider_gap_black:
        target_rem_cells = must_black_count
    else:
        target_rem_cells = 0

    leftover_cells = max(0, target_rem_cells - allocated_cells)
    if leftover_cells > 0:
        pool_ranks = [r for r in QUALITIES if r in unk_cell_mean and r not in allocated_ranks] or list(unk_cell_mean.keys())
        if set(pool_ranks) <= {'S', 'Z'}:
            assumed_grade = 'Z' if 'S' not in pool_ranks else 'S'
            rate = unk_cell_mean[assumed_grade]
        elif seen_cells >= 10 and seen_mean > 0 and not constraints['revealed_outline_ranks']:
            rate = seen_mean / seen_cells
            assumed_grade = 'board_avg'
        else:
            non_z = [e['value'] / e['cells'] for e in unknown_catalog if e['quality'] in pool_ranks and e['quality'] != 'Z']
            rates = non_z or [e['value'] / e['cells'] for e in unknown_catalog if e['quality'] in pool_ranks]
            rate = mean_without_high_outliers(rates)
            assumed_grade = '/'.join(pool_ranks)
        rem_value += leftover_cells * rate

    if ('all', None, 'avg_per_cell') in fact_map:
        eff_cells = seen_cells + max(allocated_cells, target_rem_cells)
        raw_mean = eff_cells * float(fact_map[('all', None, 'avg_per_cell')]['value'])
    else:
        raw_mean = seen_mean + rem_value

    clamped_mean = min(strict_high, max(strict_low, round(raw_mean)))
    return clamped_mean, round(rem_value), assumed_grade


def estimate_from_board(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """全仓严格上下限与均值估算，融合盘面几何、355 条图鉴、多维线索与角色被动适配。"""
    clue = snapshot.get('local_valuation') or {}
    facts = snapshot.get('confirmed_clues') or []
    board = snapshot.get('board') or {}
    all_catalog = catalog_items()
    if not all_catalog:
        if clue.get('high') is not None:
            return clue | {'source': 'clues', 'complete': True,
                           'average': round((clue['low'] + clue['high']) / 2),
                           'catalog_maximum': clue['high'],
                           'strict_low': clue['low'], 'strict_high': clue['high']}
        return None

    items = board.get('items') or []
    has_numeric_fact = any(
        f.get('metric') not in {'category_revealed', 'outline_revealed', 'quality_revealed'}
        for f in facts
    )
    if not items and not has_numeric_fact:
        if clue.get('high') is not None:
            return clue | {'source': 'clues', 'complete': True,
                           'average': round((clue['low'] + clue['high']) / 2),
                           'catalog_maximum': clue['high'],
                           'strict_low': clue['low'], 'strict_high': clue['high']}
        return None

    constraints = role_valuation_constraints(snapshot)
    rows = int(board.get('rows') or DEFAULT_ROWS)
    cols = int(board.get('columns') or DEFAULT_COLS)
    cell_class = classify_black_cells(board, black_cells_are_empty=constraints['black_cells_are_empty'])

    # 1. 为盘面已定位藏品（完整轮廓 + 虚线锚点）构造候选桶
    all_confirmed_cells: set[tuple[int, int]] = set()
    for item in items:
        all_confirmed_cells.update(occupied_cells(item))

    seen_buckets_list: list[list[dict[str, Any]]] = []
    seen_items_info: list[dict[str, Any]] = []
    matched_cells: set[tuple[int, int]] = set()
    matched_count = 0
    unmatched_count = 0
    visible_floor = 0
    size_prices, _ = price_index()

    for item in items:
        cells = occupied_cells(item)
        if cells & matched_cells:
            continue
        other_occ = all_confirmed_cells - cells
        candidates = _item_candidates(item, all_catalog, constraints, other_occ, rows, cols)
        if not candidates:
            unmatched_count += 1
            continue
        matched_cells.update(cells)
        matched_count += 1
        if item.get('kind') == 'outline' and item.get('width') and item.get('height'):
            size = tuple(sorted((item['width'], item['height'])))
            price_range = size_prices.get((item.get('category'), item.get('quality'), size))
            if price_range:
                visible_floor += price_range[0]

        # 按 (quality, category, cells) 分桶
        bucket_groups: dict[tuple[str, str, int], list[int]] = defaultdict(list)
        for entry in candidates:
            bucket_groups[(entry['quality'], entry['category'], entry['cells'])].append(entry['value'])
        item_buckets = [
            {'quality': q, 'category': c, 'cells': s, 'min': min(vals), 'max': max(vals)}
            for (q, c, s), vals in sorted(bucket_groups.items())
        ]
        seen_buckets_list.append(item_buckets)
        cand_vals = [entry['value'] for entry in candidates]
        expected_cells = (item['width'] * item['height']) if (item.get('kind') == 'outline' and item.get('width') and item.get('height')) else min(entry['cells'] for entry in candidates)
        seen_items_info.append({
            'quality': item.get('quality'),
            'category': item.get('category'),
            'expected_cells': expected_cells,
            'mean': mean_without_high_outliers(cand_vals),
            'min': min(cand_vals),
            'max': max(cand_vals),
        })

    # 2. 盘面揭露比例门槛：仅当所有格子的揭露比例 > 70% 时，才考虑已知缝隙中的必占黑格；在此之前不考虑无信息黑格。
    total_board_cells = rows * cols
    reveal_ratio = len(matched_cells) / total_board_cells if total_board_cells > 0 else 0.0
    consider_gap_black = reveal_ratio > GAP_REVEAL_RATIO_THRESHOLD and not constraints['black_cells_are_empty']

    # 检查是否存在明确指向未知藏品的数值线索（如全仓总格/总件、指定品质件数/格数/总价、指定品类总价等）
    explicit_all_unknown = any(
        f.get('scope') == 'all' and f.get('metric') in {'total_cells', 'count', 'total_value', 'avg_per_cell', 'avg_per_item'}
        for f in facts
    )
    explicit_rank_unknown = {
        f.get('qualifier') for f in facts
        if f.get('scope') == 'rank' and f.get('metric') in {'count', 'total_cells', 'total_value'}
        and isinstance(f.get('value'), (int, float)) and f['value'] > 0
    }
    explicit_cat_unknown = {
        f.get('qualifier') for f in facts
        if f.get('scope') == 'category' and f.get('metric') in {'count', 'total_cells', 'total_value'}
        and isinstance(f.get('value'), (int, float)) and f['value'] > 0
    }
    # 检查「随机1件最高品质藏品的占格数为 s 格」是否已在盘面已见藏品中满足；若未满足，必有至少 1 件未知藏品满足 (q >= 盘面最高品质, cells == s)
    hq_cands = set(constraints.get('highest_quality_candidates') or QUALITIES)
    hq_cells_req = constraints['extreme_facts'].get(('highest_quality', 'item_cells'))
    need_unknown_hq_cells = (
        hq_cells_req is not None
        and not any(
            b['quality'] in hq_cands and b['cells'] == hq_cells_req
            for item_b in seen_buckets_list for b in item_b
        )
    )

    unk_excl_ranks = set(constraints['unknown_excluded_ranks'])
    unk_excl_cats = set(constraints['revealed_categories'])
    max_item_val = constraints['max_item_value']

    if consider_gap_black or explicit_all_unknown:
        unknown_catalog = [
            entry for entry in all_catalog
            if entry['quality'] not in unk_excl_ranks
            and entry['category'] not in unk_excl_cats
            and (max_item_val is None or entry['value'] <= max_item_val)
        ]
    elif explicit_rank_unknown or explicit_cat_unknown or need_unknown_hq_cells:
        unknown_catalog = [
            entry for entry in all_catalog
            if entry['quality'] not in unk_excl_ranks
            and entry['category'] not in unk_excl_cats
            and (max_item_val is None or entry['value'] <= max_item_val)
            and (
                entry['quality'] in explicit_rank_unknown
                or entry['category'] in explicit_cat_unknown
                or (need_unknown_hq_cells and entry['quality'] in hq_cands and entry['cells'] == hq_cells_req)
            )
        ]
    else:
        unknown_catalog = []

    unk_groups: dict[tuple[str, str, int], list[int]] = defaultdict(list)
    for entry in unknown_catalog:
        unk_groups[(entry['quality'], entry['category'], entry['cells'])].append(entry['value'])
    unknown_buckets = [
        {'quality': q, 'category': c, 'cells': s, 'min': min(vals), 'max': max(vals)}
        for (q, c, s), vals in sorted(unk_groups.items())
    ]

    # 3. 计算全仓总占格几何上下界
    must_black_count = (
        len(cell_class['must_occupied']) + len(cell_class['occluded_must_occupied'])
        if consider_gap_black else 0
    )
    min_seen_cells = sum(min(b['cells'] for b in item_b) for item_b in seen_buckets_list)
    max_seen_cells = sum(max(b['cells'] for b in item_b) for item_b in seen_buckets_list)

    if explicit_all_unknown or explicit_rank_unknown or explicit_cat_unknown:
        min_total_cells = min(total_board_cells, max(min_seen_cells, len(matched_cells) + must_black_count))
        max_total_cells = total_board_cells
    elif consider_gap_black:
        # 揭露比例 > 70%：只考虑已知缝隙中的必占黑格，不把下边缘留白按满格算
        extra_req = hq_cells_req if (need_unknown_hq_cells and hq_cells_req) else 0
        min_total_cells = min(total_board_cells, max(min_seen_cells + extra_req, len(matched_cells) + must_black_count))
        max_total_cells = min(total_board_cells, max(max_seen_cells, len(matched_cells)) + max(must_black_count, extra_req))
    elif need_unknown_hq_cells and hq_cells_req:
        # 揭露比例 <= 70%，但极值占格线索证实未知区至少藏有 1 件 (最高品质候选, s格) 藏品：仅补这 1 件的格数
        min_total_cells = min(total_board_cells, min_seen_cells + hq_cells_req)
        max_total_cells = min(total_board_cells, max(max_seen_cells, len(matched_cells)) + hq_cells_req)
    else:
        # 揭露比例 <= 70% 且无显式未知线索：完全不考虑黑格
        min_total_cells = min(total_board_cells, min_seen_cells)
        max_total_cells = min(total_board_cells, max(max_seen_cells, len(matched_cells)))

    if max_total_cells <= min_seen_cells:
        unknown_buckets = []
    if not seen_buckets_list and not unknown_buckets:
        return None

    # 4. 联合 LP 求解严格上下限（若线索冲突则降级为仅盘面+几何界并标记 conflict）
    conflict = False
    solved = _solve_bounds_lp(
        seen_buckets_list, unknown_buckets, facts, constraints,
        min_total_cells, max_total_cells, strict_facts=True,
    )
    if solved is None and facts:
        conflict = True
        solved = _solve_bounds_lp(
            seen_buckets_list, unknown_buckets, [], constraints,
            min_total_cells, max_total_cells, strict_facts=False,
        )
    if solved is None:
        strict_low, strict_high = _fallback_bounds(
            seen_buckets_list, unknown_buckets, min_total_cells, max_total_cells,
        )
    else:
        strict_low, strict_high = solved

    # 与已有纯线索全仓界取交集（防越界，冲突时不倒挂）
    if clue.get('low') is not None and not conflict:
        if clue['low'] <= strict_high:
            strict_low = max(strict_low, int(clue['low']))
    if clue.get('high') is not None and not conflict:
        if clue['high'] >= strict_low:
            strict_high = min(strict_high, int(clue['high']))

    # 5. 计算期望均值（严格与 [strict_low, strict_high] 同口径并钳位在其内部）
    average_price, gap_value, assumed_grade = _estimate_mean(
        seen_items_info, unknown_catalog, facts, constraints,
        min_total_cells, max_total_cells, must_black_count,
        consider_gap_black, need_unknown_hq_cells, hq_cells_req,
        strict_low, strict_high,
    )

    total_cells_fact = next(
        (fact['value'] for fact in facts if fact.get('scope') == 'all' and fact.get('metric') == 'total_cells'),
        None,
    )
    outlines_complete = bool(items) and all(item.get('kind') == 'outline' for item in items) and (
        matched_count == len(items)
        and not board.get('occluded_cells')
        and set(map(tuple, board.get('visible_cells') or ())).issubset(matched_cells)
        and (len(matched_cells) == total_cells_fact or constraints['black_cells_are_empty']))
    complete = not conflict and (clue.get('high') is not None or outlines_complete)

    gaps = [[r, c] for r, c in cell_class['must_occupied']] if consider_gap_black else []
    basis_parts = ['全仓严格上下限' if consider_gap_black else '已揭露藏品与线索严格上下限']
    if constraints['role_notes']:
        basis_parts.append('；'.join(constraints['role_notes']))
    elif gaps:
        basis_parts.append(f'含{len(gaps)}格必占间隙')
    if conflict:
        basis_parts.append('（线索冲突已降级）')

    source = 'clues' if (clue.get('high') is not None and not conflict and not items) else 'catalog'
    return {
        'low': strict_low,
        'high': strict_high if source == 'clues' else average_price,
        'average': average_price,
        'catalog_maximum': strict_high,
        'strict_low': strict_low,
        'strict_high': strict_high,
        'visible_item_floor': visible_floor,
        'conflict': conflict,
        'basis': '｜'.join(basis_parts),
        'source': source,
        'complete': complete,
        'matched_items': matched_count,
        'matched_cells': len(matched_cells),
        'unmatched_items': unmatched_count,
        'candidate_gaps': gaps,
        'priced_gap_cells': len(gaps),
        'gap_value': gap_value,
        'gap_assumed_grade': assumed_grade if gaps else None,
        'role_constraints': {
            'highest_quality': constraints['highest_quality'],
            'excluded_ranks': constraints['unknown_excluded_ranks'],
            'revealed_categories': constraints['revealed_categories'],
            'black_cells_are_empty': constraints['black_cells_are_empty'],
            'role_notes': constraints['role_notes'],
        },
    }
