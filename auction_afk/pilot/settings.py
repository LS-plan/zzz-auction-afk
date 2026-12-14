from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
import math

import yaml

from .reader import SKILLS, VENUES


LIMITS: dict[str, int | None] = {'max_clue_bid': 0, 'max_final_bid': None, 'min_profit': 0,
                                 'risk_reserve': 50000, 'max_early_fee': 30_000}
ENTRY_FEES = {'大众场': 0, '新贵场': 50_000, '富豪场': 100_000}
VENUE_UNLOCK_FUNDS = {'大众场': 0, '新贵场': 3_000_000, '富豪场': 10_000_000}
DEFAULTS = {
    'matches': 1,
    'max_total_loss': 200_000,
    'character': 'auto',
    'venue': '大众场',
    'valuation_ratio': 35.0,
    'valuation_source': 'mixed',
    'final_bid_strategy': 'gradual',
    'automatic': False,
    'keep_diamond_loot': False,
    'auto_convert_loot': True,
    'decision_mode': 'local',
    'predictor_review': False,
    'independent_hud': True,
    'venue_predictor': True,
    'predictor_source': '',
    'predictor_python': '',
    'allow_early': False,
    'early_covered_trial': False,
    'public_opening_reserve': 80_000,
}
DECISION_MODES = {'local': '限价竞拍', 'lie_flat': '自动分红'}
VALUATION_SOURCES = {'mixed': '综合（独立优先）', 'independent': '独立估值', 'screen': '界面参考估值', 'hybrid': '混合模型（离线策略）'}
FINAL_BID_STRATEGIES = {'gradual': '逐步加价', 'one_shot': '上限一口价', 'dynamic_rl': 'RL 动态博弈（Step 5）'}


def decision_mode_for(data: dict[str, Any]) -> str:
    if 'decision_mode' in data:
        mode = data['decision_mode']
    else:
        mode = DEFAULTS['decision_mode']
    if not isinstance(mode, str) or mode not in DECISION_MODES:
        raise ValueError('决策模式设置无效')
    return mode


def read_settings(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError('设置文件应为键值配置')
    return data


def save_setting(path: Path, name: str, value: Any) -> None:
    data = read_settings(path)
    data[name] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        yaml.safe_dump(data, stream, allow_unicode=True, sort_keys=False)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def config_for(data_dir: Path) -> dict[str, Any]:
    data = read_settings(data_dir / 'settings.yml')
    decision_mode = decision_mode_for(data)
    options = DEFAULTS | {key: data[key] for key in DEFAULTS if key in data}
    # Older builds allowed a multiplier above 100. In the range-position model,
    # retain its most aggressive equivalent by clamping it to the upper endpoint.
    if type(options['valuation_ratio']) in (int, float) and math.isfinite(options['valuation_ratio']):
        options['valuation_ratio'] = min(100.0, options['valuation_ratio'])
    if options.get('max_total_loss') is None:
        options['max_total_loss'] = 0
    if (type(options['matches']) is not int or not 0 <= options['matches'] <= 999999
            or type(options['max_total_loss']) is not int or options['max_total_loss'] < 0
            or options['character'] not in ('auto', *SKILLS) or options['venue'] not in ('follow', 'bankroll', *VENUES)
            or type(options['valuation_ratio']) not in (int, float) or not math.isfinite(options['valuation_ratio'])
            or not 0 <= options['valuation_ratio'] <= 100
            or options['valuation_source'] not in tuple(VALUATION_SOURCES)
            or options['final_bid_strategy'] not in tuple(FINAL_BID_STRATEGIES)
            or type(options['automatic']) is not bool
            or type(options['public_opening_reserve']) is not int or options['public_opening_reserve'] < 0
            or type(options['keep_diamond_loot']) is not bool
            or type(options['auto_convert_loot']) is not bool):
        raise ValueError('对局数、角色、场次或策略设置无效')
    limits = LIMITS | {key: data[key] for key in LIMITS if key in data}
    if any((value is not None or key in {'min_profit', 'risk_reserve'}) and (type(value) is not int or value < 0)
           for key, value in limits.items()):
        raise ValueError('竞拍预算应为非负整数')
    raw_venue_caps = data.get('max_clue_bids') or {}
    if not isinstance(raw_venue_caps, dict) or any(
        venue not in VENUES or (cap is not None and (type(cap) is not int or cap < 0))
        for venue, cap in raw_venue_caps.items()
    ):
        raise ValueError('各场次单条线索出价上限应为非负整数')
    max_clue_bids = {venue: raw_venue_caps.get(venue) for venue in VENUES if raw_venue_caps.get(venue) is not None}
    limits = limits | {'max_clue_bids': max_clue_bids}
    venue_hard = data.get('max_final_bids', {})
    if not isinstance(venue_hard, dict) or any(
        venue not in VENUES or (cap is not None and (type(cap) is not int or cap < 0))
        for venue, cap in venue_hard.items()
    ):
        raise ValueError('各场终拍硬上限应为非负整数或留空')
    limits['max_final_bids'] = venue_hard
    opening = data.get('opening_bids', {})
    if (type(options['predictor_review']) is not bool or type(options['venue_predictor']) is not bool
            or type(options['independent_hud']) is not bool
            or not all(isinstance(options[k], str) for k in ('predictor_source', 'predictor_python'))
            or type(options['allow_early']) is not bool
            or type(options['early_covered_trial']) is not bool
            or not isinstance(opening, dict)) or any(
        type(fee) is not int or fee < 0 or type(bid) is not int or bid <= 0 for fee, bid in opening.items()
    ):
        raise ValueError('复核、抢拍或起拍价设置无效')
    opening = dict(opening)
    if options['public_opening_reserve']:
        opening[0] = max(80_000, options['public_opening_reserve'], opening.get(0, 0))
    else:
        opening.pop(0, None)
    observed = read_settings(data_dir / 'observed-opening-bids.yml')
    for fee in opening:
        seen = observed.get(str(fee))
        if type(seen) is int and seen > opening[fee]:
            opening[fee] = seen
    return options | {'limits': limits, 'max_clue_bids': max_clue_bids, 'opening_bids': opening,
                      'decision_mode': decision_mode}
