from __future__ import annotations

from typing import Any
from uuid import uuid4

from ..const import ARENA_BID_STEPS, ARENA_DISPLAY_NAMES, EMPTY_AUCTION_SECONDS
from .reader import VENUES, empty_auction
from .role_clues import role_name

LIVE_PHASES = {'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION', 'FINAL_AUCTION'}
FINAL_CONFIRM_SECONDS = 8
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
    if action in {'BUY_CLUE', 'BID_CLUE', 'EARLY_AUCTION', 'BID_FINAL'}:
        snapshot['allowed_actions'].append(action)
    return {'schema_version': 1, 'request_id': snapshot['request_id'], 'phase': snapshot['phase'],
            'action': action, 'clue_slot': slot, 'amount': value, 'max_amount': cap,
            'confidence': confidence,
            'reason': reason, 'missing': missing or []}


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
        self._purchase_state: tuple[int | None, int | None, int] | None = None

    def update(self, observation: dict[str, Any], limits: dict[str, int | None],
               *, decision_mode: str = 'local', final_bid_strategy: str = 'gradual') -> dict[str, Any]:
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
            self.character = {}
            self._purchase_state = None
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
            self._purchase_state = None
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
        snapshot.update(phase=phase, request_id=uuid4().hex, match_id=self.match_id, round=self.round,
                        confirmed_clues=facts, spent_this_match=cost, limits=dict(limits),
                        venue=None if self.venue_conflict else (self.confirmed_venue or self.venue),
                        venue_confirmed=bool(self.confirmed_venue and not self.venue_conflict),
                        venue_conflict=self.venue_conflict,
                        character=self.character, allowed_actions=['WAIT'], early_final=self.early, decision_mode=decision_mode,
                        final_bid_strategy=final_bid_strategy)
        venue_caps = limits.get('max_final_bids') or {}
        if snapshot.get('venue_confirmed') and snapshot.get('venue') in venue_caps:
            caps = (limits.get('max_final_bid'), venue_caps[snapshot['venue']])
            snapshot['limits']['max_final_bid'] = min((n for n in caps if n is not None), default=None)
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
        snapshot['purchase_transition'] = transitioning
        return snapshot


def usable_cap(snapshot: dict[str, Any], assessed_value: int) -> int:
    limits = snapshot['limits']
    cap = assessed_value - snapshot['spent_this_match'] - limits['min_profit'] - limits['risk_reserve']
    return min(cap, snapshot['balance'], limits['max_final_bid'] if limits['max_final_bid'] is not None else cap)


def public_hud_final(snapshot: dict[str, Any]) -> bool:
    return (snapshot.get('hud_public_enabled') is True and snapshot.get('venue') == '大众场'
            and snapshot.get('venue_confirmed') is True and not snapshot.get('venue_conflict')
            and snapshot.get('phase') == 'FINAL_AUCTION' and not snapshot.get('panel'))


def public_hud_target(snapshot: dict[str, Any]) -> int | None:
    if not snapshot.get('hud_final_interval') or (snapshot.get('cell_mean_evidence') or {}).get('status') == 'conflict':
        return None
    p10, median, p90 = snapshot['hud_final_interval']
    downside = median - p10
    # An expensive upper tail enlarges uncertainty, but never raises the affordable offer.
    spread = downside + min(p90 - median, downside)
    discount = (downside * spread + median + spread - 1) // (median + spread)
    return median - discount


def final_bid_cap(snapshot: dict[str, Any]) -> int | None:
    if snapshot.get('decision_mode') == 'lie_flat':
        return 0
    decision = snapshot.get('decision') or {}
    quote = decision.get('final_bid') or {}
    ceiling = quote.get('walk_away_bid')
    if type(ceiling) is not int or ceiling <= 0 or quote.get('action') not in ('bid', 'hold'):
        return None
    model = decision.get('venue_cap')
    if model is not None and (type(model) is not int or model <= 0):
        return None
    if type(model) is int:
        ceiling = min(ceiling, usable_cap(snapshot, model)) if type(snapshot.get('spent_this_match')) is int and type(snapshot.get('balance')) is int else 0
    if snapshot.get('balance') is None or snapshot.get('spent_this_match') is None:
        return None
    if public_hud_final(snapshot):
        target = public_hud_target(snapshot)
        if target is None:
            return None
        limits = snapshot['limits']
        budget = target - snapshot['spent_this_match'] - limits['min_profit']
        hard_cap = limits.get('max_final_bid')
        return min(ceiling, budget, snapshot['balance'], hard_cap if hard_cap is not None else budget)
    assessed_value = snapshot.get('hud_final_value')
    if assessed_value is None:
        return None
    return min(ceiling, usable_cap(snapshot, assessed_value))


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


def early_fee_ceiling(snapshot: dict[str, Any]) -> int | None:
    early = snapshot.get('early_auction') or {}
    fee, start = early.get('fee'), early.get('starting_bid')
    is_fione = role_name(snapshot) == '菲欧妮'
    if (snapshot.get('round') not in ((2, 3, 4) if is_fione else (2, 3)) or snapshot.get('early_final') or not early.get('available')
            or type(fee) is not int or fee <= 0 or type(start) is not int or start <= 0
            or snapshot.get('leading_clue') is not None):
        return None
    balance, spent = snapshot.get('balance'), snapshot.get('spent_this_match')
    limits = snapshot['limits']
    hard = limits.get('max_final_bid')
    fee_limit = limits.get('max_early_fee', 30_000)
    if type(fee_limit) is not int or fee > fee_limit:
        return None
    if type(balance) is not int or type(spent) is not int or (hard is not None and start > hard):
        return None

    if not any(f.get('source') in {'personal', 'auction', 'early', 'skill'} for f in snapshot.get('confirmed_clues', [])):
        return None
    decision = snapshot.get('decision') or {}
    rush = decision.get('early_auction') or {}
    low = (decision.get('prediction') or {}).get('p10')
    if (rush.get('action') == 'rush' and rush.get('rush_cost') == fee and type(low) in (int, float)
            and start + fee <= usable_cap(snapshot, int(low))):
        return fee
    return None


def clue_limit(snapshot: dict) -> int | None:
    limits = snapshot['limits']
    if limits.get('max_final_bid') == 0:
        return 0
    return (limits.get('max_clue_bids') or {}).get(snapshot.get('venue'), limits.get('max_clue_bid'))


def local_advice(snapshot: dict[str, Any]) -> dict[str, Any]:
    """只接受同局预测器决策，执行端还需复读金额、按钮与前台窗口。"""
    phase = snapshot['phase']
    if phase == 'SETTLEMENT':
        return result(snapshot, 'REVIEW', '核对本局收支。')
    if phase == 'FINAL_AUCTION':
        snapshot['final_auction'] = dict(snapshot.get('final_auction') or {}, legal_bids=[])
    buy = phase == 'CLUE_PURCHASE'
    skip = 'CONTINUE' if buy or phase == 'PUBLIC_CLUE' else 'PASS'
    wait = result(snapshot, 'WAIT', GUIDANCE.get(phase, '等待预测器确认同局画面。'))
    if (phase not in LIVE_PHASES or snapshot.get('panel') or snapshot.get('purchase_transition')
            or (snapshot.get('seconds_left') or 0) < (3 if skip == 'CONTINUE' else 1)):
        return wait
    snapshot['allowed_actions'].append(skip)
    if snapshot.get('decision_mode') == 'lie_flat':
        return result(snapshot, skip, '本轮不花币。')
    decision = snapshot.get('decision')
    if not decision or not confirmed_arena(snapshot):
        return wait
    if snapshot.get('leading_clue') is not None:
        return wait
    if (fee := early_fee_ceiling(snapshot)) is not None:
        return result(snapshot, 'EARLY_AUCTION', '已核对抢拍费用和起拍预留。', value=fee, cap=fee)
    if phase == 'FINAL_AUCTION':
        final = snapshot.get('final_auction') or {}
        cap = final_bid_cap(snapshot)
        quote = decision.get('final_bid') or {}
        if (final.get('is_leading') is not False or not valid_venue_quote(snapshot, final)
                or cap is None or quote.get('action') != 'bid' or (final.get('remaining_bids') or 0) <= 0
                or final.get('remaining_bids') != quote.get('remaining_bid_slots')):
            return wait
        minimum, step = final['minimum_bid'], final['step']
        if cap < minimum:
            return result(snapshot, 'PASS', '最低报价已超过预算。')
        maximum = minimum + (cap - minimum) // step * step
        final['legal_bids'] = sorted({minimum, maximum})
        price = maximum if snapshot.get('final_bid_strategy') == 'one_shot' else minimum
        return result(snapshot, 'BID_FINAL', '按本场步长和预算复核固定报价。', value=price, cap=maximum)
    if buy or phase == 'CLUE_AUCTION':
        pick = decision.get('clue_buy' if buy else 'clue_auction') or {}
        if pick.get('action') == ('buy_slot' if buy else 'bid_slot'):
            card = next((c for c in snapshot.get('clue_candidates', []) if c['slot'] == pick.get('slot')), None)
            price = pick.get('cost' if buy else 'current_cost')
            cap = price if buy else pick.get('safe_auction_cap')
            hard = clue_limit(snapshot)
            if (not card or not card.get('available') or not card.get('description')
                    or card['description'].split() != str(pick.get('text')).split()
                    or type(price) is not int or type(cap) is not int or price < 0 or price > cap
                    or price != card.get('price' if buy else 'next_bid')
                    or (hard is not None and price > hard) or type(snapshot.get('balance')) is not int
                    or price > snapshot['balance'] or (buy and not price and not card.get('free_claim'))):
                return wait
            card['clue_cap'] = price
            return result(snapshot, 'BUY_CLUE' if buy else 'BID_CLUE', '已核对卡面和价格。',
                          slot=card['slot'], value=price, cap=price)
    return result(snapshot, skip, '继续本轮。')
