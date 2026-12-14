from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from .advice import MatchMemory, local_advice
from .automation import settlement_revealed
from .settings import LIMITS


def compare(path: Path) -> dict:
    candidates = Counter()
    examples = []
    actual = {}
    if path.is_dir():
        files = sorted(path.rglob('events.jsonl'))
    else:
        files = [path]
    for file in files:
        profile = None
        limits = LIMITS
        completed = False
        revealed = None
        for line in file.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            if event.get('event') == 'run_settings':
                limits = LIMITS | event['limits']
            if event.get('event') in {'completed_match', 'completed_match_correction'}:
                completed = True
                if settlement_revealed(settlement := event.get('settlement') or {}):
                    revealed = settlement
            if event.get('event') != 'observation':
                continue
            saved = event['snapshot']
            if saved.get('venue'):
                profile = (saved['venue'], saved.get('valuation_ratio', 50))
            if saved['phase'] == 'SETTLEMENT' and settlement_revealed(settlement := saved.get('settlement') or {}):
                revealed = settlement
            if saved['phase'] not in {'CLUE_PURCHASE', 'CLUE_AUCTION', 'FINAL_AUCTION'} or saved.get('panel'):
                continue
            decisions = {}
            for ratio in (0, 50, 100):
                state = MatchMemory()
                state.entry_fee, state.entry_counted = 0, True
                state.early = saved.get('early_final', False)
                state.character = saved.get('character') or {}
                observed = dict(saved, new_clues=saved['confirmed_clues'], ui_spent=saved.get('spent_this_match'))
                snapshot = state.update(observed, limits, valuation_ratio=ratio,
                                        decision_mode=saved.get('decision_mode', 'local'),
                                        valuation_source=saved.get('valuation_source', 'screen'),
                                        final_bid_strategy=saved.get('final_bid_strategy', 'gradual'))
                choice = local_advice(snapshot)
                key = (choice['action'], choice['clue_slot'], choice['amount'], choice['max_amount'])
                candidates[(f'{ratio}%', saved['phase'], choice['action'])] += 1
                decisions[f'{ratio}%'] = key
            if len(set(decisions.values())) > 1 and len(examples) < 30:
                examples.append({'match': saved['match_id'], 'index': event['index'], **decisions})
        if completed and profile and revealed is not None:
            group_key = f'{profile[0]}:{profile[1]}%'
            group = actual.setdefault(group_key, {'已核实净收益局数': 0, '净收益合计': 0, '亏损局数': 0, '获拍局数': 0})
            net = revealed['personal_net']
            group['已核实净收益局数'] += 1
            group['净收益合计'] += net
            group['亏损局数'] += int(net < 0)
            group['获拍局数'] += int(revealed.get('won') is True)
    for group in actual.values():
        group['平均净收益'] = round(group['净收益合计'] / group['已核实净收益局数'], 2)
    return {'回放文件数': len(files), '实战结算按场次与参考估值区间位置': actual,
            '动作计数': {':'.join(key): value for key, value in candidates.items()},
            '比例差异示例': examples}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='同一批历史画面上的参考估值区间位置比例对照')
    parser.add_argument('path', type=Path, help='对局目录或 events.jsonl')
    print(json.dumps(compare(parser.parse_args().path), ensure_ascii=False, indent=2))
