from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
import json
from math import ceil, floor
from typing import Any
from uuid import uuid4

from .catalog_valuation import estimate_from_board
from .companion import constrain_target, refine_cell_mean, value_interval
from .hybrid_policy import hybrid_assessment, hybrid_clue_evaluation, hybrid_final_bid_decision
from .item_details import item_key, resolve_item
from .miyabi import category_clue_gain, clue_priority, role_context
from ..const import ARENA_BID_STEPS, ARENA_DISPLAY_NAMES, EMPTY_AUCTION_SECONDS
from .reader import CATEGORIES, VENUES, empty_auction, parse_stat
from .role_clues import role_clue_score, role_name
from .yeshunguang import yeshunguang_category_gain, yeshunguang_clue_priority, yeshunguang_context

SPENDING = {'BUY_CLUE', 'BID_CLUE', 'BID_FINAL', 'EARLY_AUCTION'}
LIVE_PHASES = {'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION', 'FINAL_AUCTION'}
FINAL_CONFIRM_SECONDS = 8
CATALOG_BID_BASIS = '图鉴估值（最低～均价）'
CLUE_FLOOR_BASIS = '已知线索下界'
SCREEN_FLOOR_FALLBACK = '图鉴约束冲突，使用游戏参考下限'
GUIDANCE = {
    'LOBBY': '选好场次和角色后点击匹配。',
    'VENUE_LOCKED': '点确认关闭未解锁提示，再选场次。',
    'CHARACTER_SELECT': '选好目标头像并点确定，回主页核对当前角色。',
    'MATCHING': '等待匹配成功。', 'MATCH_READY': '核对场次，点击准备。',
    'WAITING_FOR_START': '等待全员准备进入第 1 回合。',
    'EARLY_STAGE': '抢拍阶段，等待最终拍卖。',
    'FINAL_BID_TOO_LOW': '出价过低，点击确定后按最新价格重新出价。',
    'UNCERTAIN': '等待可识别的拍卖大亨画面。',
    'LOOT_SELECTION': '检查带出栏，选择左上角有白色钻石的藏品。',
    'LOOT_CONFIRM': '点击确认收下转化硬币。',
}


def result(snapshot: dict[str, Any], action: str, reason: str, *, slot: int | None = None,
           value: int | None = None, cap: int | None = None, confidence: str = 'medium',
           missing: list[str] | None = None) -> dict[str, Any]:
    estimate = snapshot.get('independent_valuation') or snapshot['local_valuation']
    if (snapshot.get('cell_mean_evidence') or {}).get('status') == 'conflict':
        estimate = None
    return {'schema_version': 1, 'request_id': snapshot['request_id'], 'phase': snapshot['phase'],
            'action': action, 'clue_slot': slot, 'amount': value, 'max_amount': cap,
            'valuation': {key: estimate[key] for key in ('low', 'high', 'basis')} if estimate else None,
            'confidence': confidence,
            'reason': reason, 'missing': missing or []}


def valuation(facts: list[dict[str, Any]]) -> dict[str, Any] | None:
    intervals = {(f['scope'], f.get('qualifier'), f['metric']): value_interval(f) for f in facts}
    total = intervals.get(('all', None, 'total_value'))
    if total is not None:
        return {'low': max(0, ceil(total[0])), 'high': floor(total[1]), 'basis': '全仓总价值'}
    for count, average, label in (('total_cells', 'avg_per_cell', '总占格 × 全仓格价'),
                                   ('count', 'avg_per_item', '总件数 × 全仓单件均价')):
        n = intervals.get(('all', None, count))
        avg = intervals.get(('all', None, average))
        if n is not None and avg is not None:
            low, high = max(0, ceil(n[0] * avg[0])), floor(n[1] * avg[1])
            if low <= high:
                return {'low': low, 'high': high, 'basis': label}

    subtotals = {}
    for group in ('category', 'rank'):
        groups = {qualifier for scope, qualifier, metric in intervals if scope == group}
        subtotal = 0
        expected = set(CATEGORIES) - {'服饰日用'} if group == 'category' else set('ZSABC')
        totals = [intervals[group, qualifier, 'total_value'] for qualifier in expected
                  if (group, qualifier, 'total_value') in intervals]
        if len(totals) == len(expected):
            return {'low': max(0, ceil(sum(a for a, b in totals))),
                    'high': floor(sum(b for a, b in totals)),
                    'basis': '全部品类总价值相加' if group == 'category' else '全部品质总价值相加'}
        for qualifier in groups:
            value = intervals.get((group, qualifier, 'total_value'))
            if value is not None:
                subtotal += max(0, ceil(value[0]))
            else:
                n = intervals.get((group, qualifier, 'count'))
                avg = intervals.get((group, qualifier, 'avg_per_item'))
                if n is not None and avg is not None:
                    subtotal += max(0, ceil(n[0] * avg[0]))
        subtotals[group] = int(subtotal)
    best = max(subtotals, key=subtotals.__getitem__)
    return {'low': subtotals[best], 'high': None, 'basis': '已知同维度分组总价下界'} if subtotals[best] else None


def _valuation_cache_key(snapshot: dict[str, Any]) -> str:
    """只提取影响全仓估价的实质输入（盘面、已确认线索、回合与角色状态）。"""
    board = snapshot.get('board') or {}
    payload = {
        'round': snapshot.get('round'),
        'early_final': bool(snapshot.get('early_final')),
        'character': snapshot.get('character') or {},
        'confirmed_clues': snapshot.get('confirmed_clues') or [],
        'local_valuation': snapshot.get('local_valuation'),
        'miyabi': snapshot.get('miyabi'),
        'yeshunguang': snapshot.get('yeshunguang'),
        'board': {
            'rows': board.get('rows'),
            'columns': board.get('columns'),
            'items': board.get('items') or [],
            'visible_cells': board.get('visible_cells') or [],
            'occluded_cells': board.get('occluded_cells') or [],
        },
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def confirmed_arena(snapshot: dict) -> str | None:
    if snapshot.get("venue_confirmed") is not True or snapshot.get("venue_conflict"):
        return None
    return next((k for k, name in ARENA_DISPLAY_NAMES.items() if name == snapshot.get("venue")), None)


def valid_venue_quote(snapshot: dict, quote: dict) -> bool:
    """以本局已确认场次为准，按钮读数和最低价只用于交叉验证。"""
    step = ARENA_BID_STEPS.get(confirmed_arena(snapshot))
    high, minimum = quote.get("highest_bid"), quote.get("minimum_bid")
    return (not quote.get('price_rejected')
            and step is not None and type(quote.get("step")) is int and quote["step"] == step
            and type(high) is int and high >= 0 and type(minimum) is int and minimum > 0
            and (minimum == high + step if high else minimum == quote.get("pending_bid")))


class MatchMemory:
    def __init__(self) -> None:
        self.match_id: str = uuid4().hex
        self.phase: str = 'WAITING'
        self.round: int | None = None
        self.entry_fee: int | None = None
        self.venue: str | None = None
        self.confirmed_venue: str | None = None
        self.venue_conflict = False
        self.early: bool = False
        self.entry_counted: bool | None = None
        self.character: dict[str, str | None] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.conflicts: set[str] = set()
        self.item_details: dict[tuple[int, int, int, int, str], dict[str, Any]] = {}
        self._valuation_key: str | None = None
        self._valuation_cache: dict[str, Any] | None = None
        self._purchase_state: tuple[int | None, int | None, int] | None = None
        self._known_outlines: dict[tuple[int, int, int, int], dict[str, Any]] = {}
        self._known_anchors: dict[tuple[int, int], dict[str, Any]] = {}

    def update(self, observation: dict[str, Any], limits: dict[str, int | None],
               valuation_ratio: float = 50.0, *, decision_mode: str = 'local',
               valuation_source: str = 'mixed', final_bid_strategy: str = 'gradual') -> dict[str, Any]:
        phase = observation['phase']
        panel = observation.get('panel')
        if panel and phase == 'UNCERTAIN' and self.phase in LIVE_PHASES:
            phase = self.phase
        lobby_states = {'LOBBY', 'VENUE_LOCKED', 'CHARACTER_SELECT', 'MATCHING', 'MATCH_READY', 'WAITING_FOR_START'}
        if phase in lobby_states and self.phase not in lobby_states:
            self.match_id = uuid4().hex
            self.round = self.entry_fee = self.entry_counted = self.venue = None
            self.confirmed_venue, self.venue_conflict = None, False
            self.early = False
            self.facts.clear()
            self.conflicts.clear()
            self.item_details.clear()
            self.character = {}
            self._valuation_key = None
            self._valuation_cache = None
            self._purchase_state = None
            self._known_outlines.clear()
            self._known_anchors.clear()
        if phase == 'LOBBY':
            self.confirmed_venue, self.venue_conflict = None, False
            self.entry_fee = observation.get('entry_fee')
            self.venue = observation.get('venue')
            self.character = observation.get('character', {})
        if phase in {'MATCH_READY', 'WAITING_FOR_START'} and observation.get('ready_venue') in VENUES:
            matched = observation['ready_venue']
            if (self.confirmed_venue and self.confirmed_venue != matched) or (self.venue and self.venue != matched):
                self.venue_conflict = True
                self.entry_fee = None
            self.confirmed_venue = matched
        current_round = observation.get('round')
        new_match = self.phase in {'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM'} and phase in LIVE_PHASES
        if new_match or (current_round == 1 and self.round is not None and self.round > 1):
            self.match_id = uuid4().hex
            self.round = None
            self.entry_fee = self.entry_counted = None
            self.venue = self.confirmed_venue = None
            self.venue_conflict = False
            self.early = False
            self.facts.clear()
            self.conflicts.clear()
            self.item_details.clear()
            self._valuation_key = None
            self._valuation_cache = None
            self._purchase_state = None
            self._known_outlines.clear()
            self._known_anchors.clear()
        if current_round is not None:
            self.round = current_round
        if phase in {'EARLY_TRANSITION', 'EARLY_STAGE'} or (phase == 'FINAL_AUCTION' and self.round is not None and self.round < 4):
            self.early = True
        if phase != 'UNCERTAIN':
            self.phase = phase
        for fact in observation.get('new_clues', []):
            key = fact['id']
            prior = self.facts.get(key)
            if key in self.conflicts:
                continue
            prior_error = prior.get('error', 0) if prior else 0
            error = fact.get('error', 0)
            if prior and abs(prior['value'] - fact['value']) > prior_error + error + 1e-8:
                self.facts.pop(key)
                self.conflicts.add(key)
            elif prior is None or error < prior_error:
                self.facts[key] = dict(fact, first_seen_round=prior.get('first_seen_round') if prior else self.round)

        spent = observation.get('ui_spent')
        if self.entry_fee and phase == 'CLUE_PURCHASE' and current_round == 1:
            if spent == 0:
                self.entry_counted = False
            elif spent == self.entry_fee and observation.get('uncharged_first_round'):
                self.entry_counted = True
        cost = None
        if spent is not None:
            if self.entry_fee == 0 or self.entry_counted is True:
                cost = spent
            elif self.entry_fee is not None and self.entry_counted is False:
                cost = spent + self.entry_fee

        facts = sorted(self.facts.values(), key=lambda fact: fact['id'])
        snapshot = {key: value for key, value in observation.items() if key not in {'new_clues', 'uncharged_first_round'}}
        if board := observation.get('board'):
            if phase in LIVE_PHASES and panel is None:
                board = self._stabilize_board(board)
            if detail := observation.get('item_detail'):
                item = resolve_item(board, detail, observation.get('item_detail_target'))
                if item is not None:
                    key = item_key(item)
                    previous = self.item_details.get(key)
                    if previous is None or Counter(detail['prices']) <= Counter(previous['prices']):
                        self.item_details[key] = detail
                        if previous != detail:
                            snapshot['resolved_item_detail'] = {'row': item['row'], 'col': item['col'], **detail}
            items = []
            for item in board['items']:
                detail = self.item_details.get(item_key(item)) if item['kind'] == 'outline' else None
                if detail and item['category'] in (None, detail['category']):
                    item = item | {'category': detail['category'], 'detail_prices': detail['prices']}
                    item.pop('catalog_id', None)
                items.append(item)
            snapshot['board'] = board | {'items': items}
        snapshot.update(phase=phase, request_id=uuid4().hex, match_id=self.match_id, round=self.round,
                        confirmed_clues=facts, spent_this_match=cost, limits=dict(limits),
                        venue=None if self.venue_conflict else (self.confirmed_venue or self.venue),
                        venue_confirmed=bool(self.confirmed_venue and not self.venue_conflict),
                        venue_conflict=self.venue_conflict,
                        character=self.character, local_valuation=valuation(facts), allowed_actions=['WAIT'],
                        valuation_ratio=valuation_ratio, early_final=self.early, decision_mode=decision_mode,
                        valuation_source=valuation_source, final_bid_strategy=final_bid_strategy)
        venue_caps = limits.get('max_final_bids') or {}
        if snapshot.get('venue_confirmed') and snapshot.get('venue') in venue_caps:
            caps = (limits.get('max_final_bid'), venue_caps[snapshot['venue']])
            snapshot['limits']['max_final_bid'] = min((n for n in caps if n is not None), default=None)
        prepare_policy(snapshot)
        if phase in LIVE_PHASES and decision_mode != 'lie_flat' and panel in (None, 'ITEM_DETAILS'):
            val_key = _valuation_cache_key(snapshot)
            if val_key != self._valuation_key:
                self._valuation_cache = estimate_from_board(snapshot)
                self._valuation_key = val_key
            estimate = dict(self._valuation_cache) if self._valuation_cache is not None else None
            snapshot['independent_valuation'] = refine_cell_mean(snapshot, estimate, conflicts=self.conflicts)
            if chosen := bid_valuation(snapshot):
                snapshot['bid_valuation'] = dict(zip(('low', 'high', 'basis'), chosen))
        if phase == 'CLUE_PURCHASE' and not panel:
            rem = snapshot.get('remaining_purchases')
            cards = snapshot.get('clue_candidates') or []
            avail_cnt = sum(1 for c in cards if c.get('available') is True)
            prev = self._purchase_state
            transitioning = (
                prev is not None
                and prev[0] == self.round
                and type(rem) is int and rem > 0 and prev[1] == rem
                and avail_cnt < prev[2]
            )
            self._purchase_state = (self.round, rem, avail_cnt)
        else:
            transitioning = False
            if phase != 'CLUE_PURCHASE':
                self._purchase_state = None
        self._allow(snapshot, purchase_transition=transitioning)
        return snapshot

    def _stabilize_board(self, board: dict[str, Any]) -> dict[str, Any]:
        """单局盘面单调记忆：防止虚线锚点或高阶藏品呼吸光效闪烁导致单帧消失或退化为 uncertain。"""
        raw_items = board.get('items') or []
        for item in raw_items:
            if item.get('kind') == 'outline' and item.get('width') and item.get('height'):
                key = (int(item['row']), int(item['col']), int(item['width']), int(item['height']))
                prev = self._known_outlines.get(key)
                if prev is None:
                    self._known_outlines[key] = dict(item)
                else:
                    merged = dict(prev)
                    for field in ('quality', 'category', 'catalog_id'):
                        if item.get(field) is not None:
                            merged[field] = item[field]
                    if item.get('detail_prices'):
                        old_dp = prev.get('detail_prices')
                        if not old_dp or len(item['detail_prices']) <= len(old_dp):
                            merged['detail_prices'] = list(item['detail_prices'])
                    self._known_outlines[key] = merged

        # 闪烁有时把同一件已揭示藏品截成更小的无信息轮廓。
        # 只有同起点、严格包含且有独立属性时，才能排除无属性的碎片。
        definite = {}
        for (r, c, w, h), item in self._known_outlines.items():
            if any(item.get(key) for key in ('quality', 'category', 'catalog_id', 'detail_prices')):
                definite.setdefault((r, c), []).append((w, h))
        for key, item in list(self._known_outlines.items()):
            r, c, w, h = key
            sizes = definite.get((r, c), [])
            if (len(sizes) == 1 and (w, h) != sizes[0]
                    and w <= sizes[0][0] and h <= sizes[0][1]):
                del self._known_outlines[key]

        outline_cells: set[tuple[int, int]] = set()
        for r, c, w, h in self._known_outlines:
            for rr in range(r, r + h):
                for cc in range(c, c + w):
                    outline_cells.add((rr, cc))

        # 已被完整轮廓覆盖的锚点自动升级移除
        for pos in list(self._known_anchors):
            if pos in outline_cells:
                self._known_anchors.pop(pos, None)

        for item in raw_items:
            if item.get('kind') == 'anchor':
                pos = (int(item['row']), int(item['col']))
                if pos in outline_cells:
                    continue
                prev = self._known_anchors.get(pos)
                if prev is None:
                    self._known_anchors[pos] = dict(item)
                else:
                    merged = dict(prev)
                    for field in ('quality', 'category'):
                        if item.get(field) is not None:
                            merged[field] = item[field]
                    self._known_anchors[pos] = merged

        merged_items = [dict(self._known_outlines[k]) for k in sorted(self._known_outlines)]
        merged_items.extend(dict(self._known_anchors[k]) for k in sorted(self._known_anchors))
        for item in raw_items:
            if item.get('kind') == 'uncertain':
                pos = (int(item['row']), int(item['col']))
                if pos not in outline_cells and pos not in self._known_anchors:
                    merged_items.append(dict(item))

        visible = {tuple(cell) for cell in board.get('visible_cells', [])}
        visible |= outline_cells | set(self._known_anchors)
        return board | {'items': merged_items, 'visible_cells': [[r, c] for r, c in sorted(visible)]}

    @staticmethod
    def _allow(snapshot: dict[str, Any], *, purchase_transition: bool = False) -> None:
        phase = snapshot['phase']
        allowed = snapshot['allowed_actions']
        if phase == 'SETTLEMENT':
            allowed.append('REVIEW')
        if phase == 'FINAL_AUCTION' and not snapshot.get('panel'):
            snapshot['final_auction'] = dict(snapshot.get('final_auction', {}), legal_bids=[])
        lie_flat = snapshot.get('decision_mode') == 'lie_flat'
        minimum_seconds = 1 if phase in {'FINAL_AUCTION', 'CLUE_AUCTION'} else 2 if lie_flat else 3
        if phase not in LIVE_PHASES or snapshot.get('panel') or (snapshot.get('seconds_left') or 0) < minimum_seconds:
            return
        if lie_flat or (snapshot.get('cell_mean_evidence') or {}).get('status') == 'conflict':
            allowed.append('CONTINUE' if phase in {'CLUE_PURCHASE', 'PUBLIC_CLUE'} else 'PASS')
            return
        trial = (snapshot.get('early_auction') or {}).get('covered_trial') is True
        if trial and phase != 'FINAL_AUCTION' and early_fee_ceiling(snapshot) is not None:
            allowed.append('EARLY_AUCTION')
            return
        if phase == 'CLUE_PURCHASE':
            remaining = snapshot.get('remaining_purchases')
            has_free = any(c.get('free_claim') and c.get('available') and c.get('price') == 0
                           and not c.get('skill_covered') for c in snapshot.get('clue_candidates', []))
            if remaining == 0 and not has_free:
                allowed.append('CONTINUE')
            elif purchase_transition:
                return
            else:
                balance = snapshot.get('balance')
                cards = snapshot['clue_candidates']
                # The active per-card button is stronger evidence than quota OCR;
                # never skip the purchase phase solely because the counter was missed.
                if (remaining is not None and remaining < 0) or balance is None:
                    return
                # A partial OCR frame is enough if at least one affordable card is fully readable.
                # Requiring all three cards to be complete can miss the purchase window.
                visible = [card for card in cards if card.get('available') is True
                           and type(card.get('price')) is int and card['price'] >= 0
                           and (remaining != 0 or card.get('free_claim'))]
                if not visible:
                    return
                if any(can_take_clue(snapshot, card, 'price') for card in visible):
                    allowed.append('BUY_CLUE')
                    return
                # 雅/叶瞬光要看到其他可用候选后才因信息重复跳过购买。
                # 金额或卡面仍在加载时，留一帧补读，避免错过未显示的好卡。
                if ('miyabi' not in snapshot and 'yeshunguang' not in snapshot) or len(visible) == len(cards):
                    allowed.append('CONTINUE')
        elif phase == 'PUBLIC_CLUE':
            allowed.append('CONTINUE')
        else:
            allowed.append('PASS')
        balance = snapshot.get('balance')
        if balance is None:
            return
        if (phase in LIVE_PHASES - {'FINAL_AUCTION'}
                and not (snapshot.get('miyabi') or {}).get('keep_rounds')
                and not (snapshot.get('yeshunguang') or {}).get('keep_rounds')
                and not (phase == 'CLUE_AUCTION' and best_category_gain(snapshot, 'next_bid') > 0)
                and early_fee_ceiling(snapshot) is not None):
            allowed.append('EARLY_AUCTION')
        if phase == 'CLUE_AUCTION':
            if snapshot.get('leading_clue') is not None:
                return
            if select_auction_clue(snapshot) is not None:
                allowed.append('BID_CLUE')
        if phase == 'FINAL_AUCTION':
            final = snapshot['final_auction']
            if final.get('is_leading') is not False or (final.get('remaining_bids') or 0) <= 0:
                return
            minimum, step = final.get('minimum_bid'), final.get('step')
            cap = final_bid_cap(snapshot)
            if not valid_venue_quote(snapshot, final) or cap is None:
                return
            if snapshot.get('final_bid_strategy') == 'dynamic_rl':
                decision = hybrid_final_bid_decision(
                    snapshot, cap=cap, minimum=minimum, step=step, highest_bid=final.get('highest_bid'),
                )
                final['dynamic_rl_decision'] = decision
                if decision['action'] == 'BID_FINAL' and decision['amount'] is not None and cap >= minimum:
                    maximum = minimum + ((cap - minimum) // step) * step
                    final['legal_bids'] = list(range(minimum, min(maximum, minimum + 49 * step) + 1, step))
                    if decision['amount'] not in final['legal_bids']:
                        final['legal_bids'].append(decision['amount'])
                        final['legal_bids'].sort()
                    allowed.append('BID_FINAL')
                return
            if cap >= minimum:
                maximum = minimum + ((cap - minimum) // step) * step
                if snapshot.get('final_bid_strategy') == 'one_shot':
                    final['legal_bids'] = list(dict.fromkeys((minimum, maximum)))
                else:
                    final['legal_bids'] = list(range(minimum, min(maximum, minimum + 49 * step) + 1, step))
                allowed.append('BID_FINAL')


def bid_valuation(snapshot: dict[str, Any]) -> tuple[int, int, str] | None:
    """决定本次报价用哪个区间，图鉴估价从最低值到去高价后的均值。"""
    evidence = snapshot.get('cell_mean_evidence') or {}
    if evidence.get('status') == 'conflict':
        return None
    reference = snapshot.get('ui_reference') or {}
    low, high = reference.get('low'), reference.get('high')
    ui = (low, high, '界面参考估值') if type(low) is int and type(high) is int and 0 <= low <= high else None
    mode = snapshot.get('valuation_source', 'mixed')
    if mode == 'screen':
        return ui
    if (snapshot.get('independent_valuation') or {}).get('conflict'):
        if (mode == 'mixed' and snapshot.get('phase') == 'FINAL_AUCTION' and not snapshot.get('panel')
                and snapshot.get('venue_confirmed') and not snapshot.get('venue_conflict') and ui and low > 0):
            return low, low, SCREEN_FLOOR_FALLBACK
        return None
    if evidence.get('status') == 'exact':
        return evidence['low'], evidence['high'], '全仓格均价唯一解'
    forecast = snapshot.get('hud_final_value')
    if mode == 'mixed' and type(forecast) is int and forecast > 0:
        return forecast, forecast, '独立预测器 P10'
    estimate = snapshot.get('independent_valuation')
    if estimate and (mode == 'independent' or estimate['complete']):
        if estimate['source'] == 'catalog':
            return (estimate['low'], estimate.get('average', estimate.get('typical', estimate['high'])),
                    CATALOG_BID_BASIS)
        return estimate['low'], estimate['high'], '独立估值'
    clue = snapshot.get('local_valuation')
    if mode == 'independent' or ui is None:
        if clue and clue['low'] > 0:
            return clue['low'], clue['low'], CLUE_FLOOR_BASIS
        if evidence.get('status') == 'bounded':
            return evidence['low'], evidence['low'], '全仓格均价可行下界'
        return None
    return ui


def _use_hybrid_final(snapshot: dict[str, Any]) -> bool:
    return snapshot.get('valuation_source') == 'hybrid' or snapshot.get('decision_mode') == 'hybrid_rl'


def reference_target(snapshot: dict[str, Any]) -> int | None:
    evidence = snapshot.get('cell_mean_evidence') or {}
    if evidence.get('status') == 'conflict':
        return None
    if _use_hybrid_final(snapshot):
        if assessed := hybrid_assessment(snapshot):
            return constrain_target(snapshot, assessed['target_budget'])
    valuation_range = bid_valuation(snapshot)
    if valuation_range is None:
        return None
    low, high, _ = valuation_range
    ratio = Decimal(str(snapshot.get('valuation_ratio', 50.0)))
    ratio = min(Decimal(100), max(Decimal(0), ratio))
    target = floor(Decimal(low) + Decimal(high - low) * ratio / 100)
    return constrain_target(snapshot, target)


def bid_basis_text(snapshot: dict[str, Any]) -> str:
    if public_hud_final(snapshot) and (target := public_hud_target(snapshot)) is not None:
        low, median, high = snapshot['hud_final_interval']
        return (f'HUD 中位估值 {median:,}，80% 预测区间 {low:,}～{high:,}，'
                f'动态预算基准 {target:,}；')
    evidence = snapshot.get('cell_mean_evidence') or {}
    if evidence.get('status') in {'bounded', 'exact'}:
        return (f"全仓格均价可行箱值 {evidence['low']:,}～{evidence['high']:,}，"
                f"预算基准 {reference_target(snapshot) or 0:,}。")
    if _use_hybrid_final(snapshot):
        if assessed := hybrid_assessment(snapshot):
            tag = '精确锁价' if assessed['exact_override'] else '预测箱值'
            beta_tag = f"β={assessed['beta']:.2f}·自适应" if assessed.get('adaptive') else f"β={assessed['beta']:.2f}"
            return (f"混合模型（{assessed['venue']} {beta_tag}）{tag} "
                    f"{assessed['predicted_value']:,}，预算基准 {assessed['target_budget']:,}；")
    selected = bid_valuation(snapshot)
    if selected is None:
        return ''
    low, high, label = selected
    return (f'{label} {low:,}～{high:,}，区间位置 {snapshot["valuation_ratio"]:g}%，'
            f'预算基准 {reference_target(snapshot):,}；')


def usable_cap(snapshot: dict[str, Any], assessed_value: int) -> int:
    limits = snapshot['limits']
    cap = assessed_value - snapshot['spent_this_match'] - limits['min_profit'] - limits['risk_reserve']
    return min(cap, snapshot['balance'], limits['max_final_bid'] if limits['max_final_bid'] is not None else cap)


def public_hud_final(snapshot: dict[str, Any]) -> bool:
    return (snapshot.get('hud_public_enabled') is True and snapshot.get('venue') == '大众场'
            and snapshot.get('venue_confirmed') is True and not snapshot.get('venue_conflict')
            and snapshot.get('phase') == 'FINAL_AUCTION' and not snapshot.get('panel'))


def public_hud_target(snapshot: dict[str, Any]) -> int | None:
    if (not snapshot.get('hud_final_interval') or (snapshot.get('cell_mean_evidence') or {}).get('status') == 'conflict'
            or (snapshot.get('independent_valuation') or {}).get('conflict')):
        return None
    p10, median, p90 = snapshot['hud_final_interval']
    downside = median - p10
    # An expensive upper tail enlarges uncertainty, but never raises the affordable offer.
    spread = downside + min(p90 - median, downside)
    discount = (downside * spread + median + spread - 1) // (median + spread)
    return constrain_target(snapshot, median - discount)


def conservative_model_budget(snapshot: dict[str, Any]) -> int | None:
    model = snapshot.get('venue_prediction') or {}
    value = model.get('conservative_value')
    if (snapshot.get('venue_confirmed') and not snapshot.get('venue_conflict')
            and model.get('venue') == snapshot.get('venue') and model.get('status') == 'active'
            and type(value) is int and value > 0 and type(snapshot.get('balance')) is int
            and type(snapshot.get('spent_this_match')) is int):
        return usable_cap(snapshot, value)
    return None


def final_bid_cap(snapshot: dict[str, Any]) -> int | None:
    if snapshot.get('decision_mode') == 'lie_flat':
        return 0
    if snapshot.get('hud_required') and not (snapshot.get('hud_final_value') or public_hud_final(snapshot)):
        return None
    if snapshot.get('balance') is None or snapshot.get('spent_this_match') is None:
        return None
    if public_hud_final(snapshot):
        target = public_hud_target(snapshot)
        if target is None:
            return None
        limits = snapshot['limits']
        budget = target - snapshot['spent_this_match'] - limits['min_profit']
        hard_cap = limits.get('max_final_bid')
        return min(budget, snapshot['balance'], hard_cap if hard_cap is not None else budget)
    assessed_value = reference_target(snapshot)
    if assessed_value is None:
        return None
    cap = usable_cap(snapshot, assessed_value)
    model_cap = conservative_model_budget(snapshot)
    if (snapshot.get('venue_prediction') or {}).get('status') == 'active' and model_cap is None:
        return None
    return min(cap, model_cap) if model_cap is not None else cap


def early_confirmation_is_worthwhile(snapshot, quote, price, cap) -> bool:
    """Submit a verified minimum before the usual window when the next steps could exhaust the budget."""
    highest, step = quote.get('highest_bid'), quote.get('step')
    remaining, own_bid = quote.get('remaining_bids'), quote.get('own_bid')
    first_bid = remaining == 5 and own_bid == 0
    if (snapshot.get('final_bid_strategy') == 'gradual' and snapshot.get('venue_confirmed') is True
            and not snapshot.get('venue_conflict') and empty_auction(quote)
            and 0 < (quote.get('seconds_left', snapshot.get('seconds_left')) or 0) <= EMPTY_AUCTION_SECONDS
            and type(price) is int and price == quote['pending_bid'] and type(cap) is int and price <= cap):
        return True
    outbid = public_hud_final(snapshot) and type(remaining) is int and 1 <= remaining < 5 and type(own_bid) is int and own_bid > 0
    return (snapshot.get('final_bid_strategy') == 'gradual'
            and snapshot.get('venue_confirmed') is True and not snapshot.get('venue_conflict')
            and bool(snapshot.get('hud_final_interval') or snapshot.get('hud_final_value'))
            and type(highest) is int and (first_bid or outbid and highest > own_bid)
            and (highest > 0 or first_bid and snapshot.get('early_final') is True)
            and type(step) is int and step > 0 and type(price) is int and price == quote.get('minimum_bid')
            and type(cap) is int and 0 <= cap - price < 2 * step)


def final_floor_cap(snapshot: dict[str, Any]) -> int:
    estimate = snapshot.get('independent_valuation') or {}
    direct = snapshot.get('local_valuation') or {}
    cells = snapshot.get('cell_mean_evidence') or {}
    if cells.get('status') == 'conflict' or estimate.get('conflict'):
        return 0
    candidates = [direct.get('low'), cells.get('low') if cells.get('status') in {'exact', 'bounded'} else None]
    candidates.append(estimate.get('visible_item_floor'))
    floor = max((v for v in candidates if type(v) is int), default=0)
    if type(snapshot.get('spent_this_match')) is not int or type(snapshot.get('balance')) is not int:
        return 0
    return max(0, usable_cap(snapshot, floor))


def early_fee_ceiling(snapshot: dict[str, Any]) -> int | None:
    """Value the chance to stop competitors collecting the remaining rounds of information."""
    early = snapshot.get('early_auction') or {}
    fee, start = early.get('fee'), early.get('starting_bid')
    trial = early.get('covered_trial') is True
    is_fione = role_name(snapshot) == '菲欧妮'
    if (snapshot.get('round') not in ((2, 3, 4) if trial or is_fione else (2, 3)) or snapshot.get('early_final') or not early.get('available')
            or type(fee) is not int or fee <= 0 or type(start) is not int or start <= 0
            or snapshot.get('leading_clue') is not None):
        return None
    facts = snapshot.get('confirmed_clues') or []
    known = valuation(facts)
    shared = valuation([f for f in facts if f.get('source') not in {'personal', 'auction', 'early', 'skill'}])
    balance, spent = snapshot.get('balance'), snapshot.get('spent_this_match')
    limits = snapshot['limits']
    hard = limits.get('max_final_bid')
    fee_limit = limits.get('max_early_fee', 30_000)
    if type(fee_limit) is not int or fee > fee_limit:
        return None
    if type(balance) is not int or type(spent) is not int or (hard is not None and start > hard):
        return None
    strategy_cap = final_bid_cap(snapshot)
    if strategy_cap is None or start > strategy_cap:
        return None
    if trial:
        ui = snapshot.get('ui_reference') or {}
        low, high = ui.get('low'), ui.get('high')
        if type(low) is not int or type(high) is not int or not 0 < low <= high:
            return None
        ceiling = min(low - spent - start - limits['min_profit'] - limits['risk_reserve'], balance - start, fee_limit)
    else:
        if not known:
            return None
        # Only private information can justify paying to cut off future public rounds.
        # Discount its value across four bidders, without assuming we win the box.
        edge = known['low'] - (shared['low'] if shared else 0)
        margin = known['low'] - spent - start - limits['min_profit'] - limits['risk_reserve']
        # Two extra random clues may help a Fione player, but do not add any
        # assumed box value. Only discount the price of an existing private advantage.
        extra = min(fee // 4, max(edge, 0) // 16) if is_fione else 0
        ceiling = min(edge // 4 + extra, margin // 4, balance - start, fee_limit)
        if snapshot.get('round') == 4:
            # No future rounds remain to cut off. Only price the two extra random
            # clues against the unresolved part of this player's final bid budget.
            ui = snapshot.get('ui_reference') or {}
            high = ui.get('high')
            if type(high) is not int or known.get('high') == known['low']:
                return None
            if type(known.get('high')) is int:
                high = min(high, known['high'])
            uncertain = max(0, min(high, hard + spent + limits['risk_reserve'] + limits['min_profit']) - known['low'])
            ceiling = min(ceiling, uncertain // 40)
    return ceiling if ceiling >= fee else None


def can_take_clue(snapshot: dict[str, Any], card: dict[str, Any], field: str) -> bool:
    price, balance = card.get(field), snapshot.get('balance')
    if (card.get('available') is not True or card.get('skill_covered') or type(price) is not int or price < 0
            or balance is None or price > min(balance, card['clue_cap'])):
        return False
    if price and (not card.get('description') or card['information_score'] < 3
                  or (snapshot.get('cell_mean_evidence') or {}).get('status') == 'exact'
                  or (snapshot.get('local_valuation') or {}).get('basis') == '全仓总价值'):
        return False
    if card.get('free_claim') and (card['information_score'] <= 0 or
            (role_name(snapshot) == '佩洛伊斯' and (snapshot.get('round') or 0) < 4 and card['information_score'] < 3)):
        return False
    if snapshot.get('decision_mode') == 'hybrid_rl' and 'rl_allow' in card:
        return bool(card['rl_allow'])
    if field == 'price' and snapshot.get('remaining_purchases') == 0 and not card.get('free_claim'):
        return False
    if 'miyabi' in snapshot:
        threshold = 1 if price == 0 else 2 if field == 'price' else 6
        return card['information_score'] >= threshold
    if 'yeshunguang' in snapshot:
        threshold = 1 if price == 0 else 3 if field == 'price' else 7
        return card['information_score'] >= threshold
    return True


def _clue_sort_key(snapshot: dict[str, Any], card: dict[str, Any], field: str) -> tuple[Any, ...]:
    price = card.get(field)
    price_val = price if type(price) is int else 10**12
    if snapshot.get('decision_mode') == 'hybrid_rl' and 'rl_utility' in card:
        return (float(card['rl_utility']), bool(card.get('outbid_self')), -price_val, -card['slot'])
    if 'yeshunguang' in snapshot:
        return (card['information_score'], card.get('category_gain', 0.0),
                bool(card.get('outbid_self')), -price_val, -card['slot'])
    return (card.get('category_gain', 0.0), card['information_score'],
            bool(card.get('outbid_self')), -price_val, -card['slot'])


def _best_value_clue(snapshot: dict[str, Any], cards: list[dict[str, Any]], field: str) -> dict[str, Any]:
    # Compare like-for-like estimates. If the frame lacks a reference interval,
    # retain the role's priority order and the price tie-breaker.
    compare_cost = snapshot.get('decision_mode') != 'hybrid_rl' and all(
        type(card.get('information_value_estimate')) is int for card in cards
    )

    def priority(card):
        free = bool(card.get('free_claim') and card['information_score'] >= 3)
        net = card['information_value_estimate'] - card[field] if compare_cost else 0
        return (free, net, _clue_sort_key(snapshot, card, field))

    return max(cards, key=priority)


def select_purchase_clue(snapshot: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, Any]:
    return _best_value_clue(snapshot, cards, 'price')


def select_auction_clue(snapshot: dict[str, Any]) -> tuple[dict[str, Any], str | None] | None:
    """先选预算内的高价值卡，缺少高价值卡时再考虑 4 分的备选。"""
    balance = snapshot.get('balance')
    if balance is None:
        return None
    candidates = [
        card for card in snapshot.get('clue_candidates', [])
        if card.get('available') is True and not card.get('skill_covered') and type(card.get('next_bid')) is int and card['next_bid'] >= 0
        and (card['next_bid'] == 0 or (card.get('description')
             and (snapshot.get('cell_mean_evidence') or {}).get('status') != 'exact'
             and (snapshot.get('local_valuation') or {}).get('basis') != '全仓总价值'))
    ]
    if not candidates:
        return None

    ranked = sorted(candidates, key=lambda c: _clue_sort_key(snapshot, c, 'next_bid'), reverse=True)
    if snapshot.get('decision_mode') == 'hybrid_rl':
        rl_allowed = [c for c in ranked if c.get('rl_allow') is True or c['next_bid'] == 0]
        if not rl_allowed:
            return None
        top = rl_allowed[0]
        if top['next_bid'] <= min(balance, top['clue_cap']):
            return top, None
        for backup in rl_allowed[1:]:
            if backup['next_bid'] <= min(balance, backup['clue_cap']):
                return backup, f"第 {top['slot']} 张超RL上限，转拍第二优先"
        return None

    primary_min = 7 if 'yeshunguang' in snapshot else 6
    affordable = [card for card in ranked if card['next_bid'] <= min(balance, card['clue_cap'])]
    primary = [card for card in affordable if card['next_bid'] == 0 or card['information_score'] >= primary_min]
    if primary:
        return _best_value_clue(snapshot, primary, 'next_bid'), None
    fallback = [card for card in affordable if card['information_score'] >= 4]
    if not fallback:
        return None
    top = ranked[0]
    reason = (f"第 {top['slot']} 张超上限，转拍第二优先" if top not in affordable else "预算内无高优先线索，选择有信息增量的备选")
    return _best_value_clue(snapshot, fallback, 'next_bid'), reason


def best_category_gain(snapshot: dict[str, Any], field: str) -> float:
    if 'miyabi' not in snapshot and 'yeshunguang' not in snapshot:
        return 0.0
    return max((card.get('category_gain', 0.0) for card in snapshot['clue_candidates']
                if can_take_clue(snapshot, card, field)), default=0.0)


def prepare_policy(snapshot: dict[str, Any]) -> None:
    """按本场实际报价设置线索止价；终拍预算单独读取 UI 参考估值区间。"""
    cards = [dict(card) for card in snapshot.get('clue_candidates', [])]
    snapshot['clue_candidates'] = cards
    floor_prices = [card.get('price', card.get('opening_price')) for card in cards]
    visible_prices = [price for price in floor_prices if type(price) is int and price > 0]
    venue = snapshot.get('venue')
    venue_caps = snapshot['limits'].get('max_clue_bids') or {}
    venue_cap = venue_caps[venue] if venue in venue_caps and venue_caps[venue] is not None else None
    configured = venue_cap if venue_cap is not None else snapshot['limits'].get('max_clue_bid')
    miyabi = role_context(snapshot) if snapshot.get('decision_mode') != 'lie_flat' else None
    yeshunguang = yeshunguang_context(snapshot) if snapshot.get('decision_mode') != 'lie_flat' and miyabi is None else None
    snapshot.pop('miyabi', None)
    snapshot.pop('yeshunguang', None)
    if miyabi is not None:
        snapshot['miyabi'] = miyabi
    if yeshunguang is not None:
        snapshot['yeshunguang'] = yeshunguang
    for card, price in zip(cards, floor_prices):
        card.pop('role_note', None)
        card.pop('category_gain', None)
        card.pop('information_value_estimate', None)
        text = card.get('description') or ''
        # 替换候选问号只用于识别它在问什么，不计入已知线索。
        candidate = parse_stat(re.sub(r'[?？]', '0', text, count=1), 'candidate')
        score = clue_rank(text, candidate, snapshot['confirmed_clues'])
        multiplier = 4
        if miyabi is not None:
            clean = re.sub(r'\s+', '', text)
            score, note = clue_priority(clean, candidate, score, miyabi)
            if coverage := category_clue_gain(clean, miyabi):
                gain, coverage_note = coverage
                card['category_gain'] = gain
                if gain > 0:
                    score, note = 16 + round(gain * 2), coverage_note
                elif not any(word in clean for word in ('轮廓', '品质', '完整信息')):
                    score, note = 0, coverage_note
            if note:
                card['role_note'] = note
            if snapshot['phase'] == 'CLUE_AUCTION':
                # 普通线索只报起拍价，补足估价的线索才适合追价。
                multiplier = 4 if score >= 11 else 2 if score >= 8 else 1
        elif yeshunguang is not None:
            clean = re.sub(r'\s+', '', text)
            score, note = yeshunguang_clue_priority(clean, candidate, score, yeshunguang)
            if coverage := yeshunguang_category_gain(clean, yeshunguang):
                gain, coverage_note = coverage
                card['category_gain'] = gain
                if gain > 0:
                    # 仅在未高于已揭示品类均价/全仓锁价时，按新增整类覆盖抬升分数
                    boost = 11 + round(gain * 3) if '完整信息' in clean else 9 + round(gain * 2)
                    if boost > score:
                        score, note = boost, coverage_note
                elif not any(word in clean for word in ('完整信息', '价值')):
                    score, note = 0, coverage_note
            if note:
                card['role_note'] = note
            if snapshot['phase'] == 'CLUE_AUCTION':
                multiplier = 4 if score >= 13 else 2 if score >= 9 else 1
        score, note, covered = role_clue_score(snapshot, card, candidate, score)
        if note:
            card['role_note'] = note
        card['skill_covered'] = covered
        base_price = price if price is not None else min(visible_prices, default=0)
        cap = base_price * multiplier
        card['information_score'] = score
        card.pop('rl_allow', None)
        card.pop('rl_utility', None)
        if snapshot.get('decision_mode') == 'hybrid_rl' and snapshot['phase'] in {'CLUE_PURCHASE', 'CLUE_AUCTION'}:
            rl = hybrid_clue_evaluation(snapshot, card, phase=snapshot['phase'], base_price=base_price)
            if rl is not None:
                card['rl_allow'] = rl['allow']
                card['rl_utility'] = rl['utility']
                cap = rl['cap']
                if rl.get('note'):
                    prev_note = card.get('role_note')
                    card['role_note'] = f"{rl['note']}｜{prev_note}" if prev_note else rl['note']
        else:
            span = snapshot.get('ui_reference') or {}
            low, high = span.get('low'), span.get('high')
            hard = snapshot['limits'].get('max_final_bid')
            if type(low) is int and type(high) is int and high >= low:
                # Heuristic value of information. A clue only refines part of the
                # uncertain value, and the benefit is discounted across four bidders.
                uncertainty = min(high - low, hard) if type(hard) is int else high - low
                card['information_value_estimate'] = uncertainty * min(max(score, 0), 12) // (4 * 20)
                cap = min(cap, card['information_value_estimate'])
            if hard == 0:
                cap = 0
        card['clue_cap'] = min(configured, cap) if configured is not None else cap
    snapshot['limits']['max_clue_bid'] = max((card['clue_cap'] for card in cards), default=configured or 0)


def clue_rank(text: str, candidate: dict[str, Any] | None, facts: list[dict[str, Any]]) -> int:
    if candidate:
        scope, qualifier, metric = candidate['scope'], candidate.get('qualifier'), candidate['metric']
        known = {fact['metric'] for fact in facts if fact['scope'] == scope and fact.get('qualifier') == qualifier}
        if metric in known or ('total_value' in known and metric in {'avg_per_item', 'avg_per_cell'}):
            return 0
        if metric == 'total_value':
            return 12 if scope == 'all' else 8 if qualifier in {'S', 'Z'} else 7
        partner = {'count': 'avg_per_item', 'avg_per_item': 'count', 'total_cells': 'avg_per_cell',
                   'avg_per_cell': 'total_cells'}.get(metric)
        if partner in known:
            return 11 if scope == 'all' else 8
        if scope == 'all':
            return 8 if metric in {'total_cells', 'avg_per_cell'} else 6
        return 5 if qualifier in {'S', 'Z'} else 3
    if '完整信息' in text:
        return 9 if '最高价值' in text or '最高品质' in text else 7 if '品类' in text else 6
    if any(word in text for word in ('最高价值', '最高品质', 'S级', 'Z级')):
        return 5
    if '所有藏品的轮廓' in text:
        return 6
    sample = re.search(r'随机显示\s*(\d+)\s*件藏品', text)
    if sample:
        attributes = sum(label in text for label in ('轮廓', '品质', '品类'))
        return min(7, 1 + attributes + int(sample[1]) // 2)
    return 2


def local_advice(snapshot: dict[str, Any]) -> dict[str, Any]:
    allowed, phase = snapshot['allowed_actions'], snapshot['phase']
    evidence = snapshot.get('cell_mean_evidence') or {}
    if evidence.get('status') == 'conflict' and phase in LIVE_PHASES:
        action = 'CONTINUE' if 'CONTINUE' in allowed else 'PASS' if 'PASS' in allowed else 'WAIT'
        return result(snapshot, action, evidence['reason'] + '，本次不花币。')
    if snapshot.get('decision_mode') == 'lie_flat' and phase in LIVE_PHASES:
        if 'CONTINUE' in allowed:
            reason = '跳过购买线索。' if phase == 'CLUE_PURCHASE' else '收下公共线索，继续。'
            return result(snapshot, 'CONTINUE', reason)
        if 'PASS' in allowed:
            reason = '跳过线索竞拍。' if phase == 'CLUE_AUCTION' else '跳过终拍出价，等待结算。'
            return result(snapshot, 'PASS', reason)
        return result(snapshot, 'WAIT', '等待下一个阶段。')
    if phase == 'EARLY_TRANSITION':
        return result(snapshot, 'WAIT', '抢拍已触发，保留已读线索，按提前决拍重新估价。')
    if phase == 'CLUE_AUCTION' and snapshot.get('leading_clue') is not None:
        slot = snapshot['leading_clue']
        return result(snapshot, 'WAIT', f'第 {slot} 张线索当前领先，等其他人报价。')
    if 'EARLY_AUCTION' in allowed:
        ceiling = early_fee_ceiling(snapshot)
        if ceiling is not None:
            early = snapshot['early_auction']
            basis = '单次试抢，界面估值下限覆盖预留' if early.get('covered_trial') else '私密线索提高已知下界'
            if role_name(snapshot) == '菲欧妮':
                basis += '，成功发起后额外获得两条随机线索'
            return result(snapshot, 'EARLY_AUCTION',
                          f"{basis}，费用 {early['fee']:,}，起拍报价预留 {early['starting_bid']:,}。",
                          value=early['fee'], cap=ceiling)
    if 'REVIEW' in allowed:
        settlement = snapshot.get('settlement', {})
        box, own = settlement.get('box_value'), settlement.get('personal_net')
        if own is None:
            return result(snapshot, 'REVIEW', '正在揭示藏品，等待完整的结算金额。')
        description = f'盲盒价值 {box:,}。' if box is not None else '结算箱值待核对。'
        description += f'个人净收益 {own:+,}。'
        return result(snapshot, 'REVIEW', description)
    if 'BID_FINAL' in allowed:
        prices = snapshot['final_auction']['legal_bids']
        budget_basis = bid_basis_text(snapshot)
        if snapshot.get('final_bid_strategy') == 'dynamic_rl':
            dec = snapshot['final_auction'].get('dynamic_rl_decision') or {}
            bid_val = dec.get('amount', prices[0])
            bid_cap = dec.get('max_amount', prices[-1])
            tag = dec.get('tag') or 'RL动态博弈'
            return result(snapshot, 'BID_FINAL', budget_basis + f'{tag}，报价 {bid_val:,}。',
                          value=bid_val, cap=bid_cap)
        if snapshot.get('final_bid_strategy') == 'one_shot':
            return result(snapshot, 'BID_FINAL', budget_basis + '报到最高可达上限，被超出后不再追价。',
                          value=prices[-1], cap=prices[-1])
        timing = '终盘从最低合法报价开始。'
        if (snapshot.get('seconds_left') or 0) > FINAL_CONFIRM_SECONDS:
            timing = (('四席均未出价，按已核起拍价出首口。' if empty_auction(snapshot['final_auction'])
                       else '当前最低价接近上限，先尝试提交一口。')
                      if early_confirmation_is_worthwhile(snapshot, snapshot['final_auction'], prices[0], final_bid_cap(snapshot))
                      else f'提前调好最低合法报价，最后 {FINAL_CONFIRM_SECONDS} 秒复核提交。')
        return result(snapshot, 'BID_FINAL', budget_basis + timing,
                      value=prices[0], cap=prices[-1])
    if phase == 'FINAL_AUCTION' and not snapshot.get('panel') and (snapshot.get('seconds_left') or 0) >= 2:
        final = snapshot['final_auction']
        if final.get('is_leading'):
            return result(snapshot, 'WAIT', '当前已领先，等待对手报价。')
        if final.get('remaining_bids') == 0:
            return result(snapshot, 'PASS', '终拍出价次数已用完。')
        minimum, balance = final.get('minimum_bid'), snapshot.get('balance')
        if minimum is not None and balance is not None and minimum > balance:
            return result(snapshot, 'PASS', f'最低出价 {minimum:,} 已超过剩余余额 {balance:,}。')
        missing = [field for field, value in (
            ('final_auction.minimum_bid', final.get('minimum_bid')), ('final_auction.own_bid', final.get('own_bid')),
            ('final_auction.remaining_bids', final.get('remaining_bids')),
            ('spent_this_match', snapshot['spent_this_match']), ('balance', snapshot.get('balance')),
        ) if value is None]
        if missing:
            return result(snapshot, 'WAIT', '缺少可核实的成本、估值或报价，先等线索。', confidence='low', missing=missing)
        cap = final_bid_cap(snapshot)
        if cap is None:
            if public_hud_final(snapshot) and not snapshot.get('hud_final_interval'):
                return result(snapshot, 'WAIT', '等待大众场终拍的新鲜 HUD 估值区间。', confidence='low',
                              missing=['hud_final_interval'])
            reason = ('图鉴约束冲突，暂无可用的游戏参考下限。'
                      if (snapshot.get('independent_valuation') or {}).get('conflict') else '等待可核实的终拍估值。')
            return result(snapshot, 'WAIT', reason, confidence='low', missing=['valuation_source'])
        if snapshot.get('final_bid_strategy') == 'dynamic_rl':
            dec = final.get('dynamic_rl_decision') or {}
            if dec.get('action') == 'WAIT':
                return result(snapshot, 'WAIT', dec.get('tag') or 'RL动态博弈·等待更佳出价时机。')
            if dec.get('action') == 'PASS' and dec.get('tag'):
                return result(snapshot, 'PASS', bid_basis_text(snapshot) + f"{dec['tag']}（最低出价 {minimum:,}）。")
        if cap >= minimum and (snapshot.get('seconds_left') or 0) > FINAL_CONFIRM_SECONDS:
            return result(snapshot, 'WAIT', f'终拍保留次数，最后 {FINAL_CONFIRM_SECONDS} 秒复核报价。')
        return result(snapshot, 'PASS', bid_basis_text(snapshot) + f'最低出价 {minimum:,} 已超过上限 {max(cap, 0):,}。')
    if 'BUY_CLUE' in allowed:
        cards = [card for card in snapshot['clue_candidates'] if can_take_clue(snapshot, card, 'price')]
        if cards:
            card = select_purchase_clue(snapshot, cards)
            description = card.get('description') or f"第 {card['slot']} 张线索（文字未完整识别）"
            note = card.get('role_note')
            reason = f'{note}｜{description}' if note else description
            return result(snapshot, 'BUY_CLUE', reason[:70], slot=card['slot'], value=card['price'], cap=None)
    if 'BID_CLUE' in allowed:
        picked = select_auction_clue(snapshot)
        if picked is not None:
            card, fallback_note = picked
            description = card.get('description') or f"第 {card['slot']} 张线索（文字未完整识别）"
            parts = [p for p in (fallback_note, card.get('role_note'), description) if p]
            reason = '｜'.join(parts)
            return result(snapshot, 'BID_CLUE', reason[:70], slot=card['slot'], value=card['next_bid'],
                          cap=min(snapshot['balance'], card['clue_cap']))
    if 'CONTINUE' in allowed:
        if phase == 'PUBLIC_CLUE':
            return result(snapshot, 'CONTINUE', '读取已有线索后继续。')
        reason = '本轮购买次数已用完。' if snapshot.get('remaining_purchases') == 0 else '当前可买线索超出预算。'
        if 'miyabi' in snapshot and snapshot.get('remaining_purchases') != 0:
            reason = '雅：当前可购线索价值低、重复或超出预算，保留硬币。'
        elif 'yeshunguang' in snapshot and snapshot.get('remaining_purchases') != 0:
            available = [card for card in snapshot['clue_candidates'] if card.get('available')]
            if available and all(0 < card['information_score'] < 3 and card.get('role_note') for card in available):
                score = max(card['information_score'] for card in available)
                notes = {card['role_note'] for card in available}
                detail = notes.pop() if len(notes) == 1 else '信息增量有限'
                reason = f'叶瞬光：{detail}（最高 {score} 分，付费至少 3 分），继续。'
            else:
                reason = '叶瞬光：当前可购线索重复、缺少配对或收益偏低，保留硬币。'
        return result(snapshot, 'CONTINUE', reason)
    if 'PASS' in allowed:
        return result(snapshot, 'PASS', '本轮线索信息增量较小，或当前没有可用竞拍卡。')
    if phase == 'CLUE_PURCHASE' and not snapshot.get('panel') and (snapshot.get('seconds_left') or 0) >= 3:
        return result(snapshot, 'WAIT', '等待购卡次数、卡片和购买按钮显示完整。')
    return result(snapshot, 'WAIT', '查看线索后关闭面板，再读取当前阶段。' if snapshot.get('panel')
                  else GUIDANCE.get(phase, '当前阶段末尾，等待下一阶段。'))
