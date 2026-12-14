from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any


DEFAULT_POLICY_PATH = Path(__file__).parent / 'assets' / 'hybrid-policy.json'


@lru_cache(maxsize=4)
def load_hybrid_policy(path: str = str(DEFAULT_POLICY_PATH)) -> dict[str, Any] | None:
    policy_file = Path(path)
    if not policy_file.is_file():
        return None
    try:
        data = json.loads(policy_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('model_type') != 'hybrid_ridge_shade_v1':
        return None
    return data


def _extract_features(snapshot: dict[str, Any], scale: float) -> tuple[list[float], int] | None:
    ind = snapshot.get('independent_valuation') or {}
    ui = snapshot.get('ui_reference') or {}

    ui_low = ui.get('low') if isinstance(ui.get('low'), int) and ui.get('low') > 0 else None
    ui_high = ui.get('high') if isinstance(ui.get('high'), int) and ui.get('high') > 0 else None
    ind_low = ind.get('low') if isinstance(ind.get('low'), int) and ind.get('low') > 0 else None
    ind_avg = ind.get('average') if isinstance(ind.get('average'), int) and ind.get('average') > 0 else None
    if ind_avg is None and isinstance(ind.get('typical'), int) and ind.get('typical') > 0:
        ind_avg = ind['typical']
    if ind_avg is None and isinstance(ind.get('high'), int) and ind.get('high') > 0:
        ind_avg = ind['high']

    if ui_low is None and ui_high is None and ind_low is None and ind_avg is None:
        return None

    ref_low = ui_low if ui_low is not None else (ind_low or 0)
    ref_high = ui_high if ui_high is not None else (ind_avg or ref_low)
    eff_ind_low = ind_low if ind_low is not None else ref_low
    eff_ind_avg = ind_avg if ind_avg is not None else ref_high

    board = snapshot.get('board') or {}
    vis_cells = len(board.get('visible_cells') or [])
    reveal = min(1.0, vis_cells / 120.0) if vis_cells else 0.0
    unrevealed = max(0.0, 1.0 - reveal)
    early = 1.0 if snapshot.get('early_final') else 0.0

    features = [
        1.0,
        eff_ind_low / scale,
        eff_ind_avg / scale,
        ref_low / scale,
        ref_high / scale,
        max(0, eff_ind_avg - eff_ind_low) / scale,
        max(0, ref_high - ref_low) / scale,
        (eff_ind_avg / scale) * unrevealed,
        (eff_ind_avg / scale) * early,
    ]
    strict_floor = ind_low if ind_low is not None else 0
    return features, strict_floor


def _resolve_beta(
    entry: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    exact_override: bool,
) -> tuple[float, bool, str | None]:
    adaptive = entry.get('adaptive_beta')
    if isinstance(adaptive, dict):
        exact_key = 'exact' if exact_override else 'est'
        clues = snapshot.get('confirmed_clues') or []
        clue_cnt = len(clues) if isinstance(clues, list) else 0
        info_key = 'low' if clue_cnt < 2 else 'mid' if clue_cnt < 4 else 'high'

        ui = snapshot.get('ui_reference') or {}
        ind = snapshot.get('independent_valuation') or {}
        ui_low = ui.get('low') if isinstance(ui.get('low'), int) else None
        ui_high = ui.get('high') if isinstance(ui.get('high'), int) else None
        ind_avg = ind.get('average') if isinstance(ind.get('average'), int) and ind.get('average') > 0 else None
        denom = ind_avg or (ui_high if ui_high and ui_high > 0 else 1)
        spread = ((ui_high - ui_low) / denom) if (ui_low is not None and ui_high is not None and ui_high >= ui_low) else 1.0
        sp_key = 'tight' if spread < 0.9 else 'wide'

        key = f'{exact_key}_{info_key}_{sp_key}'
        val = adaptive.get(key)
        if isinstance(val, (int, float)):
            return float(val), True, key
    return float(entry['beta']), False, None


def hybrid_assessment(
    snapshot: dict[str, Any],
    *,
    policy_path: Path | None = None,
) -> dict[str, Any] | None:
    """混合架构零依赖推理：
    1. 若线索已精确锁定全仓总价，直接使用精确值（符号规则优先于回归）；
    2. 否则用离线导出的 Ridge 权重预测箱值，并保证不低于严格数学下界；
    3. 按当前信息量与估值离散度查表取 PPO 学得的自适应折扣系数 beta（无表时回退固定 beta），输出终拍预算基准。
    """
    policy = load_hybrid_policy(str(policy_path or DEFAULT_POLICY_PATH))
    if policy is None:
        return None

    venue = snapshot.get('venue')
    venues = policy.get('venues') or {}
    entry = venues.get(venue) if isinstance(venue, str) else None
    venue_label = venue
    if not isinstance(entry, dict):
        return None

    weights = entry.get('weights')
    base_beta = entry.get('beta')
    if not isinstance(weights, list) or not isinstance(base_beta, (int, float)):
        return None

    # 精确线索锁价优先覆盖统计回归；保底下界 ind_low 永不打折，仅对超出保底的不确定区间乘 beta
    local_val = snapshot.get('local_valuation') or {}
    if (
        isinstance(local_val.get('low'), int)
        and isinstance(local_val.get('high'), int)
        and local_val['low'] > 0
        and local_val['low'] == local_val['high']
    ):
        pred_value = local_val['low']
        strict_floor = local_val['low']
        exact_override = True
    else:
        scale = float(policy.get('feature_scale') or 1_000_000.0)
        extracted = _extract_features(snapshot, scale)
        if extracted is None:
            return None
        features, strict_floor = extracted
        if len(weights) != len(features):
            return None
        raw_pred = sum(float(w) * f for w, f in zip(weights, features)) * scale
        pred_value = max(strict_floor, int(round(raw_pred)))
        exact_override = False

    beta, is_adaptive, beta_key = _resolve_beta(entry, snapshot, exact_override=exact_override)
    if beta <= 0.0 and not exact_override:
        target_budget = 0
    else:
        upside = max(0, pred_value - strict_floor)
        target_budget = max(0, strict_floor + math.floor(upside * beta))
    return {
        'venue': venue_label,
        'predicted_value': pred_value,
        'strict_floor': strict_floor,
        'beta': beta,
        'adaptive': is_adaptive,
        'beta_key': beta_key,
        'target_budget': target_budget,
        'exact_override': exact_override,
    }


def hybrid_clue_evaluation(
    snapshot: dict[str, Any],
    card: dict[str, Any],
    *,
    phase: str,
    base_price: int,
    policy_path: Path | None = None,
) -> dict[str, Any] | None:
    """Step 4 线索买/拍 RL 模型零依赖推理：
    结合规则信息分、整类增益、角色被动、回合数、已掌握线索数与当前价格，
    输出是否值得买/拍、建议出价上限与综合效用分。
    """
    policy = load_hybrid_policy(str(policy_path or DEFAULT_POLICY_PATH))
    if policy is None:
        return None
    venues = policy.get('venues') or {}
    venue = snapshot.get('venue')
    entry = venues.get(venue) if isinstance(venue, str) else None
    if not isinstance(entry, dict) or not isinstance(entry.get('clue_rl'), dict):
        return None

    cfg = entry['clue_rl']
    score = float(card.get('information_score') or 0.0)
    cat_gain = float(card.get('category_gain') or 0.0)
    clues = snapshot.get('confirmed_clues') or []
    confirmed_clues = len(clues) if isinstance(clues, list) else 0
    round_idx = int(snapshot.get('round') or 1)
    char_name = (snapshot.get('character') or {}).get('name')

    char_bonus = 1.2 if (char_name == '叶瞬光' and cat_gain > 0) else 1.0
    cat_w = float(cfg.get('cat_gain_weight', 2.0))
    sat_pen = min(1.5, float(cfg.get('info_saturation_penalty', 0.0)) * max(0, confirmed_clues - 2))
    outbid_bonus = 1.0 if (phase == 'CLUE_AUCTION' and card.get('outbid_self')) else 0.0
    eff_score = score + cat_w * cat_gain * char_bonus + outbid_bonus - sat_pen

    if phase == 'CLUE_PURCHASE':
        price = card.get('price')
        if not isinstance(price, int) or price < 0:
            return None
        if price == 0:
            allow = score >= 1.0
            return {
                'allow': allow,
                'cap': 0,
                'utility': score + 10.0,
                'eff_score': eff_score,
                'note': 'RL免费线索' if allow else None,
            }
        min_sc = float(cfg.get('buy_min_score_early', 3.0) if round_idx <= 2 else cfg.get('buy_min_score_late', 4.0))
        pps = max(100, int(cfg.get('buy_max_price_per_score', 6000)))
        max_price = max(0, int(round(eff_score * pps)))
        allow = eff_score >= min_sc and price <= max_price
        utility = eff_score - (price / max(1000.0, float(pps)))
        return {
            'allow': allow,
            'cap': max_price,
            'utility': round(utility, 3),
            'eff_score': round(eff_score, 2),
            'note': f'RL买卡(效用{eff_score:.1f}≥{min_sc:.1f})' if allow else None,
        }

    if phase == 'CLUE_AUCTION':
        min_sc = float(cfg.get('auction_min_score_early', 5.0) if round_idx <= 2 else cfg.get('auction_min_score_late', 6.0))
        if eff_score < min_sc:
            return {'allow': False, 'cap': 0, 'utility': round(eff_score, 3), 'eff_score': round(eff_score, 2), 'note': None}
        m4 = float(cfg.get('auction_mult_4x_score', 12.0))
        # 中价值 3x，高价值(>=6) 5x，顶级(>=m4) 6x；最终仍受用户设置的场次硬天花板保护
        mult = 6 if eff_score >= m4 else 5 if eff_score >= 6.0 else 3
        cap = max(0, int(base_price) * mult)
        pps = max(1000.0, float(cfg.get('auction_max_price_per_score', 10000)))
        next_bid = card.get('next_bid')
        price_val = next_bid if isinstance(next_bid, int) and next_bid >= 0 else base_price
        utility = eff_score - (price_val / pps)
        return {
            'allow': cap > 0,
            'cap': cap,
            'utility': round(utility, 3),
            'eff_score': round(eff_score, 2),
            'note': f'RL竞拍(效用{eff_score:.1f}·{mult}x)',
        }

    return None


def hybrid_final_bid_decision(
    snapshot: dict[str, Any],
    *,
    cap: int,
    minimum: int,
    step: int,
    highest_bid: int | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Step 5 终拍动态 5 次出价博弈子模型零依赖推理。
    硬约束：无论何种战术（诱敌抬价 / 终盘跳价 / 稳步跟价），绝不出价超过心理上限 cap。
    """
    final = snapshot.get('final_auction') or {}
    seconds_left = int(snapshot.get('seconds_left') or 0)
    remaining_bids = int(final.get('remaining_bids') or 0)
    eff_step = max(1, int(step))
    eff_highest = int(highest_bid) if isinstance(highest_bid, int) and highest_bid > 0 else max(0, minimum - eff_step)

    policy = load_hybrid_policy(str(policy_path or DEFAULT_POLICY_PATH))
    cfg: dict[str, Any] = {}
    if isinstance(policy, dict):
        venues = policy.get('venues') or {}
        venue = snapshot.get('venue')
        entry = venues.get(venue) if isinstance(venue, str) else None
        if isinstance(entry, dict) and isinstance(entry.get('final_rl'), dict):
            cfg = entry['final_rl']

    start_bid_sec = min(5, max(2, int(cfg.get('start_bid_sec', 5))))
    bait_enabled = bool(cfg.get('bait_enabled', False))
    bait_max_ratio = min(0.88, max(0.30, float(cfg.get('bait_max_ratio', 0.78))))
    bait_min_rem = int(cfg.get('bait_min_remaining_bids', 4))
    bait_agg_ratio = float(cfg.get('bait_aggression_ratio', 0.70))
    snipe_sec = min(5, max(1, int(cfg.get('snipe_sec', 4))))
    snipe_margin_ratio = float(cfg.get('snipe_margin_ratio', 0.28))
    snipe_jump_steps = int(cfg.get('snipe_jump_steps', 2))
    late_guard_ratio = min(1.0, max(0.85, float(cfg.get('late_guard_ratio', 0.97))))

    if remaining_bids <= 0 or cap < minimum:
        return {'action': 'PASS', 'amount': None, 'max_amount': None, 'tag': '超上限或无次数', 'start_bid_sec': start_bid_sec}

    assessed = hybrid_assessment(snapshot, policy_path=policy_path)
    est_value = int(assessed['predicted_value']) if assessed else max(cap, minimum)
    max_legal = minimum + ((cap - minimum) // eff_step) * eff_step

    # 1. 中段诱敌抬价窗口（start_bid_sec < seconds_left <= 10）
    if seconds_left > start_bid_sec:
        if (
            bait_enabled
            and seconds_left <= 10
            and remaining_bids >= bait_min_rem
            and est_value > 0
            and (eff_highest / est_value) >= bait_agg_ratio
        ):
            bait_limit = math.floor(cap * bait_max_ratio)
            if minimum <= bait_limit:
                return {
                    'action': 'BID_FINAL',
                    'amount': minimum,
                    'max_amount': max_legal,
                    'tag': 'RL动态博弈·诱敌抬价',
                    'start_bid_sec': start_bid_sec,
                }
        return {
            'action': 'WAIT',
            'amount': None,
            'max_amount': max_legal,
            'tag': f'RL动态博弈·保留次数等待最后 {start_bid_sec} 秒（当前剩 {seconds_left} 秒）',
            'start_bid_sec': start_bid_sec,
        }

    # 2. 末秒且仅剩 1 次机会的防踩坑保护
    eff_cap = cap
    if seconds_left <= 3 and remaining_bids == 1 and late_guard_ratio < 0.999:
        eff_cap = math.floor(cap * late_guard_ratio)
        if eff_cap < minimum:
            return {
                'action': 'PASS',
                'amount': None,
                'max_amount': None,
                'tag': 'RL动态博弈·末秒防踩坑放弃',
                'start_bid_sec': start_bid_sec,
            }
        max_legal = minimum + ((eff_cap - minimum) // eff_step) * eff_step

    # 3. 次数保护：仅剩 <=2 次出价且距离上限仍有 >=3 步空间时主动跳价，避免耗尽配额被低价抢走
    if remaining_bids <= 2 and (eff_cap - minimum) >= 3 * eff_step:
        jump = max(2, snipe_jump_steps)
        jumped = min(max_legal, minimum + jump * eff_step)
        return {
            'action': 'BID_FINAL',
            'amount': jumped,
            'max_amount': max_legal,
            'tag': f'RL动态博弈·保次数跳价 +{jump} 步',
            'start_bid_sec': start_bid_sec,
        }

    # 4. 终盘跳价/封顶窗口
    if seconds_left <= snipe_sec and snipe_jump_steps > 0 and eff_cap > 0:
        margin = (eff_cap - minimum) / eff_cap
        if margin >= snipe_margin_ratio:
            if snipe_jump_steps >= 4:
                return {
                    'action': 'BID_FINAL',
                    'amount': max_legal,
                    'max_amount': max_legal,
                    'tag': 'RL动态博弈·终盘封顶',
                    'start_bid_sec': start_bid_sec,
                }
            jumped = min(max_legal, minimum + snipe_jump_steps * eff_step)
            return {
                'action': 'BID_FINAL',
                'amount': jumped,
                'max_amount': max_legal,
                'tag': f'RL动态博弈·终盘跳价 +{snipe_jump_steps} 步',
                'start_bid_sec': start_bid_sec,
            }

    return {
        'action': 'BID_FINAL',
        'amount': minimum,
        'max_amount': max_legal,
        'tag': 'RL动态博弈·稳步跟价',
        'start_bid_sec': start_bid_sec,
    }
