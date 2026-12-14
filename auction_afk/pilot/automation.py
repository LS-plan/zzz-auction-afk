from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from ..const import ARENA_BID_STEPS, ARENA_LARGE_STEPS

from .advice import (FINAL_CONFIRM_SECONDS, LIVE_PHASES, early_confirmation_is_worthwhile, early_fee_ceiling,
                     confirmed_arena, final_bid_cap, public_hud_final, valid_venue_quote)
from .board import bounds
from .catalog_valuation import price_index
from .item_details import DETAIL_CLOSE, item_key
from .reader import SKILLS, VENUES
from .role_clues import role_name
from .settings import ENTRY_FEES, VENUE_UNLOCK_FUNDS


SETTLEMENT_ACTIONS = ('跳过结算揭示', '结算下一步')
LOOT_ACTIONS = ('带出下一步', '确认折算藏品')
FINAL_CONFIRM_POINT = (1648, 1030)
FINAL_SMALL_RAISE_POINT = (1481, 840)


def draft_raise(info: dict, target: int, snapshot: dict) -> tuple[str, tuple[int, int]] | None:
    """只选能准确到达目标价的加价按钮，不在这里提交。"""
    pending, step, large = info.get('pending_bid'), info.get('step'), info.get('large_step')
    if type(pending) is not int or type(step) is not int or step <= 0 or not 0 <= pending < target:
        return None
    gap = target - pending
    arena = confirmed_arena(snapshot)
    if not arena or step != ARENA_BID_STEPS[arena]:
        return None
    expected = ARENA_LARGE_STEPS[arena]
    if (type(large) is int and large == expected and step < large <= gap and (gap - large) % step == 0
            and info.get('large_raise_button')):
        return '调高大档出价', (1694, 840)
    if gap % step == 0 and info.get('small_raise_button'):
        return '调高出价', FINAL_SMALL_RAISE_POINT
    return None


@dataclass(frozen=True)
class LeadingDraft:
    match_id: str
    venue: str
    highest: int
    remaining: int
    before: int
    step: int
    large_step: int | None
    target: int
    balance: int


@dataclass(frozen=True)
class FinalSubmission:
    value: int
    highest_bid: int
    remaining_bids: int
    step: int

    def matches(self, live: dict[str, Any], snapshot: dict[str, Any]) -> bool:
        balance = live.get('balance')
        minimum = live.get('minimum_bid')
        highest = live.get('highest_bid')
        if (not valid_venue_quote(snapshot, live) or type(balance) is not int or self.value > balance or type(minimum) is not int or self.value < minimum
                or type(highest) is not int or highest < self.highest_bid or self.value <= highest
                or live.get('step') != self.step or self.step <= 0 or (self.value - minimum) % self.step
                or live.get('remaining_bids') != self.remaining_bids or not 1 <= self.remaining_bids <= 5
                or live.get('is_leading') is not False or self.value <= self.highest_bid
                or (live.get('seconds_left') or 0) < 1 or '已领先' in live.get('submit_label', '')):
            return False
        # The UI may exclude the venue fee from its running spend. Preserve the
        # previously established adjustment, then reprice against the fresh wallet.
        old_spend, new_spend = snapshot.get('ui_spent'), live.get('ui_spent')
        total_cost = snapshot.get('spent_this_match')
        if (type(old_spend) is not int or type(new_spend) is not int or type(total_cost) is not int
                or not 0 <= old_spend <= total_cost or new_spend < old_spend
                or (not public_hud_final(snapshot) and snapshot.get('ui_reference')
                    and snapshot['ui_reference'] != live.get('ui_reference'))):
            return False
        checked = snapshot | {'balance': balance, 'spent_this_match': total_cost + new_spend - old_spend,
                              'ui_reference': live.get('ui_reference')}
        cap = final_bid_cap(checked)
        if cap is None or self.value > cap:
            return False
        return (live.get('confirm_button') is True and live.get('submit_label') == '确认出价'
                and live.get('pending_bid') == self.value)


@dataclass
class RejectedFinalWatch:
    match_id: str
    round_id: int
    venue: str
    order: FinalSubmission
    own_before: int
    submitted_at: float
    dismissed_at: float | None = None
    post_board: tuple | None = None
    first_read_id: str | None = None
    first_read_at: float = 0.


def ranked_own_quote(quote: dict) -> int | None:
    rows = quote.get('bid_ranking') or []
    if len(rows) != 4 or not all(r.get('rank') == i and type(r.get('amount')) is int and
                                r['amount'] >= 0 and type(r.get('self')) is bool for i,r in enumerate(rows,1)):
        return None
    amounts = [r['amount'] for r in rows]
    own = [r['amount'] for r in rows if r['self']]
    if (len(own) == 1 and own[0] == quote.get('own_bid') and amounts == sorted(amounts, reverse=True)
            and amounts[0] == quote.get('highest_bid')):
        return own[0]
    return None


@dataclass(frozen=True)
class EarlyRequest:
    match_id: str
    round_id: int | None
    phase: str
    fee: int
    balance: int
    spent: int
    covered_trial: bool = False
    attempt: int = 1
    opened_at: float = 0.0
    submitted_at: float | None = None


@dataclass(frozen=True)
class Command:
    name: str
    point: tuple[int, int]
    token: tuple[Any, ...]
    drag_from: tuple[int, int] | None = None
    spend_once: bool = False
    final_bid: FinalSubmission | None = None
    early_request: EarlyRequest | None = None
    early_dialog: tuple[str, int | None] | None = None
    inspect_item: tuple[int, int, int, int, str] | None = None
    leading_draft: LeadingDraft | None = None


@dataclass(frozen=True)
class MatchResult:
    duration_seconds: float | None
    personal_net: int | None


def reveal_in_progress(raw: dict[str, Any], known_cells: int) -> bool:
    # Require a gap of four cells for border and animation artifacts.
    shown = raw.get('revealed_cells_while_animating')
    return type(shown) is int and 0 < shown <= known_cells - 4


def settlement_revealed(settlement: dict[str, Any]) -> bool:
    box, cost, winner_net, personal_net = (settlement.get(key) for key in ('box_value', 'winner_total_cost', 'winner_net', 'personal_net'))
    others = settlement.get('other_net_by_seat') or {}
    if settlement.get('sold') is False:
        return (settlement.get('won') is False and type(box) is int and box > 0
                and cost is None and winner_net is None and settlement.get('hammer_price') is None
                and set(others) == {'1P', '2P', '3P', '4P'}
                and all(type(n) is int and n <= 0 for n in others.values())
                and type(personal_net) is int and personal_net == others['1P'])
    if (not all(type(amount) is int for amount in (box, cost, winner_net, personal_net))
            or min(box, cost) < 0 or box - cost != winner_net or len(others) != 3
            or not set(others) <= {'1P', '2P', '3P', '4P'} or any(type(amount) is not int for amount in others.values())):
        return False
    if settlement.get('won') is True:
        return '1P' not in others and personal_net == winner_net
    return settlement.get('won') is False and others.get('1P') == personal_net


class AuctionCycle:
    def __init__(self, settings: dict[str, Any]) -> None:
        self.target = None if settings['character'] == 'auto' else settings['character']
        self.lie_flat = settings.get('decision_mode') == 'lie_flat'
        self.venue = settings['venue']
        self.bankroll_mode = self.venue == 'bankroll'
        self.bankroll_prices: dict[str, int] = {}
        self.bankroll_blocked: set[str] = set()
        self.bankroll_reserve = int((settings.get('limits') or {}).get('risk_reserve') or 0)
        self.limit = settings['matches']
        self.max_total_loss = settings.get('max_total_loss') or 0
        self.final_bid_strategy = settings['final_bid_strategy']
        self.keep_diamond_loot = settings.get('keep_diamond_loot', True) is True
        self.auto_convert_loot = settings.get('auto_convert_loot') is True
        self.loot_next_sent: tuple[str, float] | None = None
        self.one_shot_submitted: set[str] = set()
        self.last_submitted_slot: dict[str, int] = {}
        self.rejection_watch: RejectedFinalWatch | None = None
        self.recovered_slots: set[tuple[str, int]] = set()
        self.last_leading_draft: LeadingDraft | None = None
        self.leading_sent_at = 0.0
        self.trailing_observation: tuple[tuple, float] | None = None
        self.trailing_retry_sent = False
        self.purchase_quota_used: dict[tuple[str, int], int] = {}
        self.claimed_free_slots: set[tuple[str, int, int]] = set()
        self.perlois_free_claims: dict[str, int] = {}
        self.clue_offer: dict[tuple[str, int], tuple[int, int, str]] = {}
        self.count = 0
        self.settled: set[str] = set()
        self.match_started: tuple[str, float] | None = None
        self.settlement_seen: tuple[str, float] | None = None
        self.settlement_changed_at = 0.0
        self.skipped_reveals: set[str] = set()
        self.exited_settlements: set[str] = set()
        self.final_board_id: str | None = None
        self.previous_cell_count = 0
        self.min_known_cells = 0
        self.verified_settlement: tuple[str, dict[str, Any]] | None = None
        self.previous_settlement: dict[str, Any] | None = None
        self.last_result: MatchResult | None = None
        self.pending_net_match: str | None = None
        self.known_net_count = 0
        self.total_net = 0
        self.paid: set[tuple[Any, ...]] = set()
        self.recent: tuple[Any, ...] | None = None
        self.last_send = 0.0
        self.attempts = 0
        self.scanned: set[tuple[Any, ...]] = set()
        self.panel_tabs: set[str] = set()
        self.panel_trigger: tuple[Any, ...] | None = None
        self.clue_panel_close: tuple[str, float] | None = None
        self.scroll_to_top = False
        self.confirmed_skill: str | None = None
        self.pending_skill: str | None = None
        self.role_checks = 0
        self.role_mismatch: tuple[str, float] | None = None
        self.pending_early: EarlyRequest | None = None
        self.early_debit_request: EarlyRequest | None = None
        self.early_debit_reads = 0
        self.early_disabled_match: str | None = None
        self.recovery_note: str | None = None
        self.lobby_wait: str | None = None
        self.dismissed_interrupt: str | None = None
        self.room_ack_at: float | None = None
        self.recovery_buttons: set[tuple[str, str]] = set()
        self.low_notice_sent = False
        self.claimed_rewards: set[tuple[str, str, int]] = set()
        self.entry_token: tuple[Any, ...] | None = None
        self.awaiting_match = False
        self.queue_seen = False
        self.ready_sent = False
        self.ready_point: tuple[int, int] | None = None
        self.returned_lobby_at: float | None = None
        self.locked = False
        self.stop_reason: str | None = None
        self.completed = False
        self.completion_reason: str | None = None
        self.detail_request: Command | None = None
        self.detail_opened_at = 0.0
        self.detail_seen = False
        self.detail_stage: tuple[Any, ...] | None = None
        self.inspected_items: set[tuple[int, int, int, int, str]] = set()
        self.inspect_match_id: str | None = None

    def should_stop(self) -> bool:
        if self.limit and self.count >= self.limit:
            return True
        if self.max_total_loss and self.known_net_count > 0 and -self.total_net >= self.max_total_loss:
            return True
        return False

    def role_matches_lobby(self, raw: dict[str, Any]) -> bool:
        if self.target is None:
            return True
        character = raw.get('character') or {}
        expected = SKILLS[self.target]
        return self.confirmed_skill == expected and character.get('name') == self.target and character.get('skill') == expected

    def lobby_selection(self, raw: dict[str, Any]) -> str | None:
        venue = raw.get('venue')
        if (raw.get('phase') != 'LOBBY' or raw.get('panel') or venue not in VENUES
                or raw.get('highlighted_venues') != [venue] or not (raw.get('venue_buttons') or {}).get(venue)):
            return None
        return venue

    def entry_fee_allowed(self, venue: str, fee: int) -> bool:
        return (type(fee) is int and fee == ENTRY_FEES.get(venue)
                and (fee == 0 or not self.lie_flat))

    def bankroll_target(self, raw: dict[str, Any]) -> str | None:
        balance = raw.get('lobby_balance')
        if self.lobby_selection(raw) is None or type(balance) is not int:
            return None
        unavailable = set(raw.get('locked_venues') or ()) | self.bankroll_blocked
        for venue in reversed(VENUES):
            fee = (raw.get('venue_fees') or {}).get(venue)
            target = self.bankroll_prices.get(venue)
            if target is None:
                target = (raw.get('recommended_bankroll') or {}).get(venue) if venue == '大众场' else 0
            if (venue not in unavailable and (raw.get('venue_buttons') or {}).get(venue)
                    and self.entry_fee_allowed(venue, fee) and type(target) is int and target >= 0
                    and balance >= max(VENUE_UNLOCK_FUNDS[venue], fee + target + self.bankroll_reserve)):
                return venue
        return None

    def lobby_match_point(self, raw: dict[str, Any], venue: str, fee: int, balance: int) -> tuple[int, int] | None:
        if (self.lobby_selection(raw) != venue or (self.venue != 'follow' and venue != self.venue)
                or (self.bankroll_mode and self.bankroll_target(raw) != venue)
                or venue in (raw.get('locked_venues') or ()) or not self.role_matches_lobby(raw)
                or not self.entry_fee_allowed(venue, fee) or type(balance) is not int or balance < fee
                or (raw.get('venue_fees') or {}).get(venue) != fee
                or raw.get('match_fee') != fee or raw.get('entry_fee') != fee or raw.get('lobby_balance') != balance):
            return None
        return raw.get('match_point')

    def ready_venue_matches(self, raw: dict[str, Any]) -> bool:
        venue = raw.get('ready_venue')
        return bool(raw.get('phase') == 'MATCH_READY' and not raw.get('panel') and self.awaiting_match
                    and self.entry_token and venue in VENUES and self.entry_token[4] == venue
                    and self.entry_fee_allowed(venue, self.entry_token[5])
                    and self.venue in ('follow', venue))

    def _still_revealing(self, match_id: str, raw: dict[str, Any]) -> bool:
        return self.final_board_id == match_id and reveal_in_progress(raw, self.min_known_cells)

    def settlement_click_point(self, command: Command, fresh: dict[str, Any]) -> tuple[int, int] | None:
        if (fresh.get('phase') != 'SETTLEMENT' or fresh.get('panel') or not fresh.get('next')
                or fresh.get('settlement_audit_mismatch')):
            return None
        point = fresh.get('settlement_next_point')
        if (not isinstance(point, (tuple,list)) or len(point) != 2 or not all(type(v) is int for v in point)
                or not 866 <= point[0] <= 1054 or not 877 <= point[1] <= 950):
            return None
        match_id = command.token[0]
        result = fresh.get('settlement') or {}
        if command.name == SETTLEMENT_ACTIONS[0]:
            if (match_id in self.skipped_reveals or match_id in self.settled or not self._still_revealing(match_id, fresh)
                    or type(result.get('box_value')) is not int or result['box_value'] < command.token[4]
                    or result.get('winner_total_cost') != command.token[5] or settlement_revealed(result)):
                return None
        elif (command.name != SETTLEMENT_ACTIONS[1] or match_id in self.exited_settlements
              or self.verified_settlement != (match_id, result) or not settlement_revealed(result)):
            return None
        return tuple(point)

    def loot_button(self, match_id: str, raw: dict[str, Any], now: float) -> tuple[int, int] | None:
        proof = self.verified_settlement
        if (not self.auto_convert_loot or not proof or proof[0] != match_id
                or proof[1].get('won') is not True or match_id not in self.exited_settlements):
            return None
        if raw.get('phase') == 'LOOT_SELECTION':
            items = raw.get('loot')
            if (raw.get('confirm_label') == LOOT_ACTIONS[0] and items
                    and all(item.get('selected') is False for item in items)
                    and (not self.loot_next_sent or self.loot_next_sent[0] != match_id)):
                return raw.get('loot_next')
        elif raw.get('phase') == 'INTERRUPT' and raw.get('action') == 'keep_loot':
            started = self.loot_next_sent
            if (started and started[0] == match_id and 0 <= now - started[1] <= 12
                    and self.recent and self.recent[0] == match_id
                    and self.recent[2:4] == ('LOOT_SELECTION', LOOT_ACTIONS[0])):
                return raw.get('loot_confirm')
        return None

    def refreshed_control(self, command: Command, fresh: dict[str, Any], now: float | None = None) -> tuple[int,int] | None:
        if command.token[2] != fresh.get('phase') or fresh.get('panel'):
            return None
        if command.name in LOOT_ACTIONS:
            if now is None or (command.name == LOOT_ACTIONS[1]
                               and fresh.get('message') != command.token[5]):
                return None
            point = self.loot_button(command.token[0], fresh, now)
            return point if point and max(abs(a-b) for a,b in zip(command.point,point)) <= 8 else None
        if command.name == '打开角色选择':
            return command.point if self.target else None
        if command.name == '关闭角色选择':
            return fresh.get('role_close') if self.target is None else None
        if command.name == '确定角色':
            if (self.target and fresh.get('pending_character') == self.target and fresh.get('pending_skill') == SKILLS[self.target]
                    and fresh.get('role_locked') is False):
                return fresh.get('role_confirm')
            return None
        if command.name == f'选中{self.target}':
            return (fresh.get('character_buttons') or {}).get(self.target)
        if command.drag_from and fresh['phase'] == 'CHARACTER_SELECT':
            return command.point if tuple(fresh.get('character_scroll') or ()) == command.token[4:6] else None
        if command.token[2] == 'INTERRUPT':
            notice, message, label = command.token[4:7]
            if fresh.get('notice') != notice or fresh.get('message') != message:
                return None
            if command.name == '确认跳过未购线索':
                if (now is None or not self.continue_precedes_prompt(command.token[0], command.token[1], now)
                        or fresh.get('action') != 'skip'):
                    return None
                point = fresh.get('skip_confirm')
            else:
                point = fresh.get('ack') if fresh.get('ack_label') == label else None
            return point if point and max(abs(a-b) for a,b in zip(command.point,point)) <= 8 else None
        return fresh.get('confirm')

    def continue_precedes_prompt(self, match_id: str, round_id: int | None, now: float) -> bool:
        return bool(round_id in (1, 2, 3, 4) and self.recent == (match_id, round_id, 'CLUE_PURCHASE', '继续')
                    and 0 <= now-self.last_send <= 6)

    def track_item_details(self, raw: dict[str, Any], match_id: str, round_id: int | None, now: float) -> None:
        request = self.detail_request
        if request is None:
            return
        if request.token[:2] != (match_id, round_id) or raw['phase'] in {
            'ROUND_TRANSITION', 'EARLY_TRANSITION', 'EARLY_STAGE', 'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM', 'LOBBY',
        } or (raw['phase'] in LIVE_PHASES and raw['phase'] != request.token[2]):
            self.detail_request = None
        elif raw.get('panel') == 'ITEM_DETAILS' and (self.detail_seen or now - self.detail_opened_at < 2.5):
            self.detail_seen = True
            raw['item_detail_target'] = request.inspect_item
        elif self.detail_seen:
            self.detail_request = None

    def awaiting_lobby_transition(self, raw: dict[str, Any], now: float) -> bool:
        phase = raw['phase']
        if self.room_ack_at is not None and self.dismissed_interrupt == '对局已结束':
            if phase == 'SETTLEMENT':
                self.room_ack_at = None
            elif phase == 'LOBBY' and self.match_started and self.match_started[0] not in self.settled:
                self.stop_reason = '对局结束后未取得结算，停止自动匹配。'
                return True
        if phase != 'LOBBY':
            self.returned_lobby_at = None
            # MatchMemory can allocate a new ID on a stale ready frame. Do not
            # let that frame count as queue evidence or trigger a second action.
            if self.room_ack_at is not None:
                if now - self.room_ack_at >= 8:
                    self.stop_reason = '房间同步异常确认后未返回大厅，已停止重复点击。'
                return True
            if phase in {'MATCHING', 'MATCH_READY', 'WAITING_FOR_START'}:
                self.queue_seen = True
            if phase in {'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM'}:
                self.awaiting_match, self.entry_token = False, None
            return False
        if not self.awaiting_match:
            return False
        if self.returned_lobby_at is None:
            self.returned_lobby_at = now
        self.lobby_wait = '匹配已提交，等待转场或确认已返回大厅'
        if now - self.returned_lobby_at < 8:
            return True
        token = self.entry_token
        if token is None and raw.get('entry_fee') != 0:
            self.stop_reason = '无法核对上一次收费匹配的余额，已停止重复入场。'
            return True
        if token and token[5] > 0:
            if not self.queue_seen or raw.get('lobby_balance') != token[6]:
                self.stop_reason = '收费匹配未确认取消或余额未恢复，已停止重复入场。'
                return True
            self.paid.discard(token)
        self.awaiting_match, self.entry_token = False, None
        self.lobby_wait = None
        return False

    def leading_draft(self, quote: dict, snapshot: dict) -> LeadingDraft | None:
        from .venue_learning import prediction_cap

        venue = snapshot.get('venue')
        if (not valid_venue_quote(snapshot, quote) or self.lie_flat or self.final_bid_strategy != 'gradual' or snapshot.get('decision_mode') != 'local'
                or snapshot.get('final_bid_strategy') != 'gradual' or snapshot.get('phase') != 'FINAL_AUCTION'
                or snapshot.get('panel') or not snapshot.get('match_id') or venue not in VENUES
                or self.venue not in ('follow', venue) or snapshot.get('venue_confirmed') is not True
                or snapshot.get('venue_conflict') or (self.entry_token and self.entry_token[4] != venue)):
            return None
        highest, step, before = (quote.get(k) for k in ('highest_bid', 'step', 'pending_bid'))
        remaining, wallet = quote.get('remaining_bids'), snapshot.get('balance')
        if (not all(type(x) is int for x in (highest, step, before, remaining, wallet))
                or highest <= 0 or step <= 0 or remaining not in range(1, 6)
                or before < highest or (before - highest) % step or quote.get('minimum_bid') != highest + step
                or quote.get('is_leading') is not True or quote.get('submit_label') != '已领先'
                or quote.get('small_raise_button') is not True or quote.get('own_bid') != highest):
            return None
        rows = quote.get('bid_ranking') or []
        if (len(rows) != 4 or rows[0] != {'rank': 1, 'amount': highest, 'self': True}
                or any(row.get('rank') != rank or row.get('self') is not False or type(row.get('amount')) is not int
                       or not 0 <= row['amount'] < highest for rank, row in enumerate(rows[1:], 2))):
            return None
        cap = final_bid_cap(snapshot)
        model = snapshot.get('venue_prediction')
        model_cap = prediction_cap(snapshot, model)
        if cap is None or (model and model.get('status') == 'active' and model_cap is None and not public_hud_final(snapshot)):
            return None
        if model_cap is not None:
            cap = min(cap, model_cap)
        target = highest + min(2, (cap - highest) // step) * step
        if before + step > target:
            return None
        draft = LeadingDraft(snapshot['match_id'], venue, highest, remaining, before, step,
                             quote.get('large_step'), target, wallet)
        last = self.last_leading_draft
        if (last and (last.match_id, last.venue, last.highest) == (draft.match_id, venue, highest)
                and (before != last.before + last.step or step != last.step or remaining != last.remaining)):
            return None
        return draft

    def can_retry_after_outbid(self, quote: dict, snapshot: dict, now: float) -> bool:
        last = self.last_leading_draft
        if not last or (last.match_id, last.venue, last.before) != (
                snapshot['match_id'], snapshot.get('venue'), quote.get('pending_bid')):
            return True
        highest = quote.get('highest_bid')
        rows = quote.get('bid_ranking') or []
        own_rows = [r for r in rows if r.get('self') is True]
        if (self.trailing_retry_sent or snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict')
                or quote.get('is_leading') is not False or '已领先' in quote.get('submit_label', '')
                or quote.get('step') != last.step or quote.get('remaining_bids') != last.remaining
                or type(highest) is not int or highest <= last.highest or quote.get('own_bid') != last.highest
                or len(rows) != 4 or rows[0].get('self') is not False or rows[0].get('rank') != 1
                or rows[0].get('amount') != highest or len(own_rows) != 1 or own_rows[0].get('amount') != last.highest):
            self.trailing_observation = None
            return False
        key = (last, highest)
        if not self.trailing_observation or self.trailing_observation[0] != key:
            self.trailing_observation = key, now
            return False
        # 原领先调档可能未生效。两次独立读到同一反超榜单及旧草稿后，允许一次正常调档。
        return now - self.leading_sent_at >= 1.5 and now - self.trailing_observation[1] >= 0.4

    def watch_dispatched_final(self, command: Command, quote: dict, snapshot: dict, now: float) -> None:
        """Only a mouse dispatch acknowledged by the controller can be linked to a later explicit refusal."""
        bid = command.final_bid
        own = ranked_own_quote(quote)
        if (not bid or own is None or self.final_bid_strategy != 'gradual' or self.lie_flat
                or snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict')
                or snapshot.get('venue') not in VENUES or type(snapshot.get('round')) is not int
                or (snapshot['match_id'], bid.remaining_bids) in self.recovered_slots):
            return
        self.rejection_watch = RejectedFinalWatch(snapshot['match_id'], snapshot['round'], snapshot['venue'], bid, own, now)

    def dismissed_final_rejection(self, token: tuple, now: float) -> None:
        watch = self.rejection_watch
        if (watch and watch.dismissed_at is None and token[:2] == (watch.match_id, watch.round_id)
                and 0 <= now - watch.submitted_at <= 5):
            watch.dismissed_at = now

    def observe_final_rejection(self, raw: dict, snap: dict, now: float) -> None:
        watch = self.rejection_watch
        if watch is None:
            return
        if (snap.get('match_id') != watch.match_id or snap.get('round') != watch.round_id
                or snap.get('venue') != watch.venue or snap.get('venue_confirmed') is not True or snap.get('venue_conflict')
                or raw.get('panel') or raw['phase'] not in ('FINAL_AUCTION', 'FINAL_BID_TOO_LOW')
                or now - (watch.dismissed_at or watch.submitted_at) > (8 if watch.dismissed_at is not None else 5)):
            self.rejection_watch = None
            return
        if raw['phase'] == 'FINAL_BID_TOO_LOW':
            if watch.post_board is not None:
                self.rejection_watch = None
            return
        if watch.dismissed_at is None:
            # A normal board separated the submission and the popup. Its cause is ambiguous.
            self.rejection_watch = None
            return
        q, order = raw.get('final_auction') or {}, watch.order
        own, highest, minimum = ranked_own_quote(q), q.get('highest_bid'), q.get('minimum_bid')
        if (own != watch.own_before or q.get('remaining_bids') != order.remaining_bids
                or q.get('is_leading') is not False or q.get('step') != order.step
                or type(highest) is not int or highest < order.value or minimum != highest + order.step
                or (raw.get('seconds_left') or 0) < 2 or (highest == own)):
            self.rejection_watch = None
            return
        signature = (own, highest, minimum, order.remaining_bids)
        frame_id = snap.get('request_id')
        if not frame_id:
            return
        if signature != watch.post_board:
            watch.post_board, watch.first_read_id, watch.first_read_at = signature, frame_id, now
            return
        if frame_id == watch.first_read_id or now - watch.first_read_at < 0.15:
            return
        from .venue_learning import prediction_cap
        cap = final_bid_cap(snap)
        model = snap.get('venue_prediction')
        model_cap = prediction_cap(snap, model)
        if (cap is None or minimum > cap
                or (model and model.get('status') == 'active' and model_cap is None and not public_hud_final(snap))
                or (model_cap is not None and minimum > model_cap)):
            self.rejection_watch = None
            return
        key = (watch.match_id, order.remaining_bids)
        if self.last_submitted_slot.get(watch.match_id) == order.remaining_bids and key not in self.recovered_slots:
            self.last_submitted_slot[watch.match_id] = order.remaining_bids + 1
            self.recovered_slots.add(key)
            self.recovery_note = f'终拍固定报价 {order.value:,} 已被拒绝，两帧核实本人价格和次数未变，按新价格重新评估。'
        self.rejection_watch = None

    def command(self, raw: dict[str, Any], snap: dict[str, Any], advice: dict[str, Any], now: float) -> Command | None:
        phase = raw['phase']
        if phase in {'LOBBY', 'SETTLEMENT', 'LOOT_SELECTION'}:
            self.claimed_rewards.clear()
        self.observe_final_rejection(raw, snap, now)
        if phase == 'FINAL_AUCTION' and self.rejection_watch and self.rejection_watch.dismissed_at is not None:
            # Keep the board visible for the second read before opening any clue panel.
            return None
        if self.awaiting_lobby_transition(raw, now):
            return None
        if phase == 'LOBBY':
            self.room_ack_at = None
        if phase not in {'INTERRUPT', 'UNCERTAIN'}:
            self.dismissed_interrupt = None
        if phase not in {'FINAL_BID_TOO_LOW','UNCERTAIN'}:
            self.low_notice_sent = False
        match_id = snap['match_id']
        round_id = snap['round']
        seconds = raw.get('seconds_left') or 0
        if phase == 'FINAL_AUCTION' and not raw.get('panel') and snap.get('board'):
            if self.final_board_id != match_id:
                self.final_board_id, self.min_known_cells, self.previous_cell_count = match_id, 0, 0
            count = len({tuple(cell) for cell in snap['board'].get('visible_cells', [])})
            self.min_known_cells = max(self.min_known_cells, min(count, self.previous_cell_count))
            self.previous_cell_count = count

        if phase in LIVE_PHASES | {'ROUND_TRANSITION', 'EARLY_TRANSITION', 'EARLY_STAGE', 'EARLY_CONFIRM'}:
            if self.match_started is None or self.match_started[0] != match_id:
                self.match_started = (match_id, now)
        if phase in {'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM'}:
            if self.settlement_seen is None or self.settlement_seen[0] != match_id:
                self.settlement_seen = (match_id, now)
                self.previous_settlement = None
                self.settlement_changed_at = now
            ended = self.settlement_seen[1]
            settlement = raw.get('settlement') or {}
            previous = self.previous_settlement or {}
            ready = (not raw.get('settlement_audit_mismatch') and settlement_revealed(settlement)
                     and settlement == self.previous_settlement)
            if settlement != self.previous_settlement:
                self.settlement_changed_at = now
            self.previous_settlement = settlement
            if match_id not in self.settled:
                if phase == 'SETTLEMENT' and not ready:
                    box, old_box, cost = settlement.get('box_value'), previous.get('box_value'), settlement.get('winner_total_cost')
                    point = raw.get('settlement_next_point')
                    if (point and not raw.get('settlement_audit_mismatch') and match_id not in self.skipped_reveals
                            and type(box) is int and type(old_box) is int and box > old_box
                            and type(cost) is int and cost > 0 and cost == previous.get('winner_total_cost')
                            and self._still_revealing(match_id, raw)):
                        cmd = Command(SETTLEMENT_ACTIONS[0], tuple(point), (match_id, round_id, phase, SETTLEMENT_ACTIONS[0], box, cost))
                        if self.settlement_click_point(cmd, raw) is not None:
                            return cmd
                    if settlement.get('sold') is False and now - ended >= 7:
                        self.stop_reason = '流拍结算缺少稳定的四席收支，已保留现场记录。'
                    elif now - self.settlement_changed_at >= 30 or now - ended >= 90:
                        self.stop_reason = '结算数字未能核对，已保留结算页和现场记录。'
                    return None
                net = settlement['personal_net'] if ready else None
                started = self.match_started
                duration = round(ended - started[1], 3) if started and started[0] == match_id else None
                self.last_result = MatchResult(duration, net)
                self.pending_net_match = None if ready else match_id
                if ready:
                    self.verified_settlement = match_id, settlement.copy()
                    self.known_net_count += 1
                    self.total_net += net
                self.settled.add(match_id)
                self.count += 1
            elif ready and self.pending_net_match == match_id and self.last_result is not None:
                self.verified_settlement = match_id, settlement.copy()
                net = settlement['personal_net']
                self.last_result = replace(self.last_result, personal_net=net)
                self.pending_net_match = None
                self.known_net_count += 1
                self.total_net += net

        def click(name: str, point: tuple[int, int], *revision: Any, paid: bool = False,
                  final_bid: FinalSubmission | None = None, early_request: EarlyRequest | None = None,
                  early_dialog: tuple[str, int | None] | None = None,
                  inspect_item: tuple[int, int, int, int, str] | None = None) -> Command | None:
            token = (match_id, round_id, phase, '提交终拍出价' if final_bid else name, *revision)
            if paid and token in self.paid:
                return None
            if token == self.recent:
                if self.attempts >= 3 or now - self.last_send < 1.7:
                    return None
            return Command(name, point, token, spend_once=paid, final_bid=final_bid,
                           early_request=early_request, early_dialog=early_dialog, inspect_item=inspect_item)

        if phase in {'EARLY_TRANSITION', 'EARLY_STAGE', 'FINAL_AUCTION'}:
            self.early_disabled_match = match_id
        request = None if self.lie_flat else self.pending_early
        if request and (request.match_id != match_id or phase in {'EARLY_TRANSITION', 'EARLY_STAGE', 'FINAL_AUCTION', 'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM'}):
            self.pending_early = request = None
        if phase == 'EARLY_CONFIRM':
            confirmed_fee = raw.get('payment')
            if request and request.submitted_at is not None:
                if now - request.submitted_at < 2.5 or not raw.get('cancel'):
                    return None
                return click('取消提前竞拍', raw['cancel'], early_dialog=('cancel', None))
            if request and request.round_id == round_id and confirmed_fee == request.fee and self.early_disabled_match != match_id:
                if raw.get('confirm'):
                    return click('确认提前竞拍', raw['confirm'], request.fee, request.attempt, paid=True,
                                 early_dialog=('confirm', request.fee))
                if now - request.opened_at < 2.5:
                    return None
                self.abandon_early(match_id, '抢拍确认未推进，取消弹窗后继续本局。')
            else:
                self.abandon_early(match_id, '抢拍弹窗与本方请求不匹配，取消后继续本局。')
            if raw.get('cancel'):
                return click('取消提前竞拍', raw['cancel'], early_dialog=('cancel', None))
            return None

        panel = raw.get('panel')
        if panel == 'ITEM_DETAILS':
            if self.detail_request and not raw.get('item_detail') and seconds >= 7 and now - self.detail_opened_at < 1.5:
                return None
            return click('关闭藏品详情', DETAIL_CLOSE, panel)
        if self.detail_request:
            if now - self.detail_opened_at < 1.5:
                return None
            self.detail_request = None
        if panel in {'RECORD','TABLE'}:
            if self.clue_panel_close and self.clue_panel_close[0] == match_id and now - self.clue_panel_close[1] < 2.5:
                return None
            if self.panel_trigger is not None:
                self.panel_tabs.add(panel)
                if 'RECORD' not in self.panel_tabs:
                    return click('读取线索记录', (1152, 94), self.panel_trigger)
                if 'TABLE' not in self.panel_tabs:
                    return click('读取线索表格', (1390, 94), self.panel_trigger)
                self.scanned.add(self.panel_trigger)
            return click('关闭已有线索', (1773, 94), panel)
        if panel:
            return None
        if phase in LIVE_PHASES and raw.get('record_button'):
            self.clue_panel_close = None

        if phase == 'INTERRUPT':
            notice = raw.get('notice')
            action = raw.get('action')
            self.pending_early = None
            self.rejection_watch = self.last_leading_draft = self.trailing_observation = None
            if self.dismissed_interrupt == notice:
                if now - self.last_send >= 8:
                    self.stop_reason = f'「{notice}」处理后仍未消失，已停止重复点击。'
                return None
            if action in ('room_error','reconnect') and (match_id,action) in self.recovery_buttons:
                self.stop_reason = f'同一匹配再次出现「{notice}」，请核对连接与本局收支。'
                return None
            if action == 'keep_loot' and self.loot_next_sent and self.loot_next_sent[0] == match_id:
                point = self.loot_button(match_id, raw, now)
                return click(LOOT_ACTIONS[1], point, notice, raw['message'], '确认', 'convert_loot') if point else None
            point, label = raw.get('ack'), raw.get('ack_label')
            name = {'cancel':'取消未核实操作', 'keep_loot':'取消放弃带出物品', 'room_error':'确认房间同步异常',
                    'skip':'取消跳过未购线索'}.get(action, '处理匹配或网络提示')
            if action == 'room_error' and notice == '对局已结束':
                name = '确认对局已结束'
            if raw.get('skip_confirm') and self.continue_precedes_prompt(match_id,round_id,now):
                point, label, name = raw['skip_confirm'], '确认跳过', '确认跳过未购线索'
            if point:
                return click(name, point, notice, raw.get('message'), label, action)
            self.stop_reason = f'检测到「{raw.get("message") or notice}」，未核实安全按钮，需要在游戏内处理。'
            return None
        if phase == 'AUCTION_HUB':
            return click('进入拍卖大亨', (1500, 742))
        if phase == 'LOBBY':
            self.lobby_wait = None
            if self.locked:
                self.stop_reason = '所选拍卖场未解锁。'
                return None
            if self.limit and self.count >= self.limit:
                self.completed = True
                self.completion_reason = f'已完成 {self.count} 局并返回大厅'
                return None
            if self.max_total_loss and self.known_net_count > 0 and -self.total_net >= self.max_total_loss:
                self.completed = True
                self.completion_reason = f'累计净亏损 {-self.total_net:,} 已达到止损上限 {self.max_total_loss:,}，返回大厅自动停止'
                return None
            self.pending_early = None
            selected = self.lobby_selection(raw)
            if selected is None:
                self.lobby_wait = '等待读取场次名称和唯一高亮的卡片'
                return None
            if self.bankroll_mode:
                target = self.bankroll_target(raw)
                if target is None:
                    self.lobby_wait = '等待核实钱包或本金达到可用场次的竞拍预算'
                    return None
                self.venue = target
            if self.venue != 'follow' and selected != self.venue:
                if self.venue in (raw.get('locked_venues') or ()):
                    self.stop_reason = f'{self.venue}未解锁。'
                    return None
                point = (raw.get('venue_buttons') or {}).get(self.venue)
                return click(f'选择{self.venue}', point, selected, self.venue) if point else None
            if not self.role_matches_lobby(raw):
                if self.role_checks >= 3:
                    self.stop_reason = f'大厅未能验证{self.target}的「{SKILLS[self.target]}」，已停止匹配。'
                    return None
                return click('打开角色选择', (1783, 900))
            self.role_checks = 0
            fee, balance = raw.get('entry_fee'), raw.get('lobby_balance')
            if type(fee) is not int or type(balance) is not int:
                self.lobby_wait = '大厅等待识别入场费和余额'
                return None
            if not self.entry_fee_allowed(selected, fee):
                self.stop_reason = ('大众场入场费必须为零，已停止匹配。' if selected == '大众场'
                                    else '当前模式不允许该场次的入场费，已停止匹配。')
                return None
            if fee > 0 and balance < fee:
                self.stop_reason = '当前余额不足以支付入场费。'
                return None
            self.scroll_to_top = False
            point = self.lobby_match_point(raw, selected, fee, balance)
            if not point:
                self.lobby_wait = '等待场次、卡片入场费、匹配费用和余额相符'
                return None
            return click('匹配', point, selected, fee, balance, paid=fee > 0)
        if phase == 'VENUE_LOCKED':
            if self.target and self.recent and self.recent[2] == 'CHARACTER_SELECT':
                self.stop_reason = f'{self.target}未满足解锁条件，已停止匹配。'
                return None
            if self.bankroll_mode and self.venue in VENUES and self.recent and self.recent[3] == f'选择{self.venue}':
                self.bankroll_blocked.add(self.venue)
            else:
                self.locked = True
            return click('关闭场次未解锁提示', raw['confirm']) if raw.get('confirm') else None
        if phase == 'CHARACTER_SELECT':
            self.lobby_wait = None
            if self.target is None:
                return click('关闭角色选择', raw['role_close']) if raw.get('role_close') else None
            if raw.get('pending_character') == self.target:
                if raw.get('role_locked') is True:
                    self.stop_reason = f'{self.target}未解锁，已停止匹配。'
                    return None
                actual, expected = raw.get('pending_skill'), SKILLS[self.target]
                if actual != expected or not raw.get('role_confirm'):
                    reason = f'{self.target}应显示「{expected}」，现场读取「{actual or "未知"}」，等待可用确认按钮'
                    self.lobby_wait = reason
                    if self.role_mismatch is None or self.role_mismatch[0] != reason:
                        self.role_mismatch = reason, now
                    elif now - self.role_mismatch[1] >= 5:
                        self.stop_reason = reason
                    return None
                self.role_mismatch, self.pending_skill = None, actual
                return click('确定角色', raw['role_confirm'], self.target, actual)
            self.role_mismatch = None
            point = raw.get('character_buttons', {}).get(self.target)
            if point:
                if self.recent and self.recent[3] == f'选中{self.target}' and self.attempts >= 3:
                    self.stop_reason = f'角色列表未能选中{self.target}，请检查解锁状态。'
                    return None
                return click(f'选中{self.target}', point)
            thumb = raw.get('character_scroll')
            if thumb:
                top, bottom = thumb
                middle = (top + bottom) // 2
                if bottom >= 828 and not self.scroll_to_top:
                    self.scroll_to_top = True
                    command = click('拖动角色列表到顶部', (1063, 389), top, bottom)
                    return Command(command.name, command.point, command.token, (1063, middle)) if command else None
                if bottom < 844:
                    command = click('下滑角色列表', (1063, 852), top, bottom)
                    return Command(command.name, command.point, command.token, (1063, middle)) if command else None
                if self.scroll_to_top:
                    self.stop_reason = f'可选角色列表中未找到{self.target}，已停止匹配。'
            return None
        if phase == 'MATCH_READY':
            if not self.ready_venue_matches(raw):
                self.ready_point = None
                if self.entry_token and raw.get('ready_venue') in VENUES and raw['ready_venue'] != self.entry_token[4]:
                    self.stop_reason = '匹配弹窗的场次与本次已核验的入场请求不同，已停止准备。'
                return None
            point = raw.get('ready_point')
            previous = self.ready_point
            self.ready_point = point
            if (not self.ready_sent and point and previous
                    and max(abs(a - b) for a, b in zip(point, previous)) <= 6):
                return click('准备', point)
            return None
        if phase in {'ROUND_TRANSITION', 'EARLY_TRANSITION'}:
            return click('通过抢拍提示' if phase == 'EARLY_TRANSITION' else '通过回合提示', (960, 527))
        if phase == 'FINAL_BID_TOO_LOW':
            if self.low_notice_sent:
                if now - self.last_send >= 8:
                    self.stop_reason = '价格提示确认后仍未消失，已停止重复点击。'
                return None
            return click('确认出价过低提示', raw['confirm']) if raw.get('confirm') else None
        if phase == 'SETTLEMENT':
            point = raw.get('settlement_next_point')
            if not point or raw.get('settlement_audit_mismatch'):
                return None
            cmd = click(SETTLEMENT_ACTIONS[1], tuple(point))
            return cmd if cmd is not None and self.settlement_click_point(cmd, raw) is not None else None
        if phase == 'LOOT_SELECTION':
            point = self.loot_button(match_id, raw, now)
            return click(LOOT_ACTIONS[0], point) if point else None
        if phase == 'LOOT_CONFIRM':
            kind = raw.get('reward_kind', 'settlement')
            amount = raw.get('reward_amount')
            if (raw.get('confirm') and type(amount) is int and amount > 0
                    and (match_id, kind, amount) not in self.claimed_rewards):
                return click('确认获得', raw['confirm'], kind, amount)
            return None
        if phase not in {'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION', 'FINAL_AUCTION'}:
            return None

        if self.lie_flat:
            if phase in {'CLUE_PURCHASE', 'PUBLIC_CLUE'} and raw.get('continue_button') and seconds >= 2:
                return click('继续', (1644, 1031))
            return None

        action = advice['action']
        value = advice['amount']
        early = raw.get('early_auction', {})
        if request:
            since = request.submitted_at if request.submitted_at is not None else request.opened_at
            if now - since < 2.0:
                return None
            if request.submitted_at is None:
                self.abandon_early(match_id, '未读到抢拍付款弹窗，已停止本局的额外抢拍请求。')
            else:
                # 原阶段仍会收尾。扣款和发起席位可在之后不同的画面得到验证。
                self.pending_early = None

        remaining = raw.get('remaining_purchases')
        if self.inspect_match_id != match_id:
            self.inspect_match_id = match_id
            self.inspected_items.clear()
        stage = (match_id, round_id, phase)
        if (seconds >= 10 and round_id is not None and stage != self.detail_stage
                and snap.get('valuation_source') != 'screen' and action == 'CONTINUE'
                and (phase == 'PUBLIC_CLUE' or phase == 'CLUE_PURCHASE' and remaining == 0)):
            if item := self.item_to_inspect(snap):
                key = item_key(item)
                x1, y1, x2, y2 = bounds(item['row'], item['col'], item['height'], item['width'])
                self.detail_stage = stage
                return click('查看藏品详情', ((x1 + x2) // 2, (y1 + y2) // 2), key, inspect_item=key)
        # 新回合先补读上一轮竞拍到的整类揭示，避免按过期的覆盖范围买卡。
        review_categories = (phase == 'CLUE_PURCHASE' and round_id is not None and round_id > 1 and remaining != 0
                             and bool((snap.get('miyabi') or {}).get('categories_missing')))
        review_key = (match_id, round_id, phase, '购买前读品类' if review_categories else remaining)
        read_clues = (review_categories or phase == 'PUBLIC_CLUE' or (phase == 'CLUE_PURCHASE' and remaining == 0)
                      or (phase == 'FINAL_AUCTION' and seconds >= FINAL_CONFIRM_SECONDS + 12 and advice['action'] in {'WAIT', 'BID_FINAL'}
                          and not snap.get('local_valuation') and not snap.get('hud_final_interval')
                          and not raw.get('final_auction', {}).get('is_leading')))
        if (action != 'EARLY_AUCTION' and raw.get('record_button') and read_clues
                and seconds >= 7 and review_key not in self.scanned):
            point = (1482, 1034) if phase == 'CLUE_AUCTION' else (948, 1037) if phase == 'FINAL_AUCTION' else (1323, 1034)
            command = click('打开已有线索', point, review_key)
            if command:
                self.panel_trigger = review_key
                self.panel_tabs.clear()
                return command
        if seconds < (1 if phase in {'FINAL_AUCTION', 'CLUE_AUCTION'} else 2):
            return None
        if phase == 'FINAL_AUCTION' and raw.get('final_auction', {}).get('is_leading') is True:
            draft = self.leading_draft(raw['final_auction'], snap) if action == 'WAIT' else None
            if draft is None:
                return None
            cmd = click('领先预调出价', FINAL_SMALL_RAISE_POINT, draft.venue, draft.highest,
                        draft.remaining, draft.before, draft.step, draft.target)
            return replace(cmd, leading_draft=draft) if cmd else None
        if action == 'EARLY_AUCTION' and self.early_disabled_match != match_id:
            balance, spent = raw.get('balance'), raw.get('ui_spent')
            opening_price = early.get('starting_bid')
            hard_cap = snap['limits'].get('max_final_bid')
            if (type(opening_price) is int and opening_price > 0 and (hard_cap is None or opening_price <= hard_cap)
                    and type(round_id) is int and round_id >= 2 and type(value) is int
                    and balance is not None and 0 < value and value + opening_price <= balance and spent is not None
                    and early.get('available') and early.get('fee') == value and 'EARLY_AUCTION' in snap.get('allowed_actions', [])
                    and early_fee_ceiling(snap) is not None):
                opening = EarlyRequest(match_id, round_id, phase, value, balance, spent,
                                       covered_trial=early.get('covered_trial') is True)
                return click('发起提前竞拍', (989, 1047), value, opening.attempt, early_request=opening)
        if action in {'BUY_CLUE', 'BID_CLUE'}:
            if action not in snap.get('allowed_actions', []) or type(round_id) is not int:
                return None
            if self.early_debit_request and self.early_debit_reads == 1 and type(value) is int and value > 0:
                # 钱包及投入刚首次对上抢拍费，再读一帧才允许下一笔付款改变金额。
                return None
            if action == 'BID_CLUE' and not self.can_offer_clue(raw, match_id, round_id):
                return None
            card = next((c for c in raw.get('clue_candidates', []) if c['slot'] == advice['clue_slot']), None)
            checked = next((c for c in snap.get('clue_candidates', []) if c['slot'] == advice['clue_slot']), {})
            free = bool(action == 'BUY_CLUE' and card and card.get('free_claim') and value == 0)
            if action == 'BUY_CLUE':
                if free:
                    if ((match_id, round_id, card['slot']) in self.claimed_free_slots or
                            (role_name(snap) == '佩洛伊斯' and self.perlois_free_claims.get(match_id, 0) >= 3)):
                        return None
                elif (value == 0 or type(remaining) is not int or remaining < 1
                      or remaining >= self.purchase_quota_used.get((match_id, round_id), remaining + 1)):
                    return None
            if (card and card['available'] and type(value) is int and value >= 0 and value <= checked.get('clue_cap', -1)
                    and card.get('price' if action == 'BUY_CLUE' else 'next_bid') == value):
                return click('购买线索' if action == 'BUY_CLUE' else '竞价线索', (1688, 447 + 216 * (card['slot'] - 1)),
                             card['slot'], value, card['description'], raw.get('remaining_purchases'),
                             free, role_name(snap), paid=True)
        if raw.get('continue_button') and action in {'PASS', 'CONTINUE'}:
            if phase == 'CLUE_PURCHASE' and (action != 'CONTINUE' or 'CONTINUE' not in snap['allowed_actions']):
                return None
            return click('继续', (1644, 1031))
        if action == 'BID_FINAL':
            if self.final_bid_strategy == 'one_shot' and match_id in self.one_shot_submitted:
                return None
            if self.recent and self.recent[3] == '打开已有线索' and now - self.last_send < 1.0:
                return None
            info = raw.get('final_auction', {})
            balance, highest, remaining = raw.get('balance'), info.get('highest_bid'), info.get('remaining_bids')
            minimum = info.get('minimum_bid')
            cap = final_bid_cap(snap)
            if (not valid_venue_quote(snap, info) or self.venue not in ('follow', snap['venue'])
                    or (self.entry_token and self.entry_token[4] != snap['venue'])
                    or type(value) is not int or type(cap) is not int or value > cap or balance is None or value > balance
                    or (value - minimum) % info['step']
                    or type(highest) is not int or highest < 0 or type(remaining) is not int or not 1 <= remaining <= 5
                    or remaining >= self.last_submitted_slot.get(match_id, 6)
                    or minimum is None or value < minimum or info.get('is_leading') is not False
                    or value not in snap.get('final_auction', {}).get('legal_bids', [])):
                return None
            pending, step = info.get('pending_bid'), info.get('step')
            if type(step) is not int or step <= 0 or type(pending) is not int or pending < 0:
                return None
            # 浮动最低价会随对手临时加价，无法锁定支付额，只提交复读一致的固定报价。
            if pending == value and info.get('confirm_button') is True and info.get('submit_label') == '确认出价':
                if (snap.get('final_bid_strategy') in {'gradual', 'one_shot'} and seconds > FINAL_CONFIRM_SECONDS
                        and not early_confirmation_is_worthwhile(snap, info, value, cap)):
                    return None
                submission = FinalSubmission(value, highest, remaining, step)
                return click('确认出价', FINAL_CONFIRM_POINT, value, highest, remaining, paid=True, final_bid=submission)
            if not self.can_retry_after_outbid(info, snap, now):
                return None
            if adjustment := draft_raise(info, value, snap):
                return click(*adjustment, pending, value, balance)
            if pending > value and (pending - value) % step == 0 and info.get('lower_button'):
                return click('调低出价', (1269, 840), pending, value, balance)
        return None

    def can_offer_clue(self, raw: dict[str, Any], match_id: str, round_id: int) -> bool:
        if raw.get('leading_clue') is not None or any(c.get('leading_self') for c in raw.get('clue_candidates', [])):
            return False
        prior = self.clue_offer.get((match_id, round_id))
        if prior is None:
            return True
        _, value, _ = prior
        previous_card = self.prior_clue_card(raw, match_id, round_id)
        highest = previous_card.get('leading_bid')
        return previous_card.get('outbid_self') is True and type(highest) is int and highest > value

    def prior_clue_card(self, raw: dict[str, Any], match_id: str, round_id: int) -> dict[str, Any]:
        prior = self.clue_offer.get((match_id, round_id))
        if not prior:
            return {}
        slot, _, description = prior
        cards = [c for c in raw.get('clue_candidates', []) if description and c.get('description') == description]
        if len(cards) == 1:
            return cards[0]
        return next((c for c in cards if c['slot'] == slot), {})

    def abandon_early(self, match_id: str, reason: str) -> None:
        self.pending_early = None
        if self.early_disabled_match != match_id:
            self.early_disabled_match = match_id
            self.recovery_note = reason

    def observe_early_debit(self, raw: dict[str, Any], match_id: str) -> dict[str, Any] | None:
        request = self.early_debit_request
        if request is None:
            return None
        phase = raw['phase']
        if (request.match_id != match_id or phase in {'LOBBY', 'SETTLEMENT', 'FINAL_AUCTION', 'LOOT_SELECTION'}
                or (raw.get('early_stage') or {}).get('initiator') == 'other'):
            self.early_debit_request = None
            return None
        balance, spent = raw.get('balance'), raw.get('ui_spent')
        matches = (phase in {request.phase, 'EARLY_STAGE'} and raw.get('round') == request.round_id
                   and not raw.get('panel') and not raw.get('early_auction')
                   and type(balance) is int and type(spent) is int
                   and request.balance - balance == spent - request.spent == request.fee)
        self.early_debit_reads = self.early_debit_reads + 1 if matches else 0
        if self.early_debit_reads < 2:
            return None
        self.early_debit_request = None
        return {'match_id': match_id, 'round': request.round_id, 'fee': request.fee, 'status': 'paid',
                'balance_before': request.balance, 'balance_after': balance,
                'spent_before': request.spent, 'spent_after': spent,
                'source': 'submitted_and_verified_wallet_spend'}

    def item_to_inspect(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        index, _ = price_index()
        candidates = []
        for item in (snapshot.get('board') or {}).get('items', []):
            if (item['kind'] != 'outline' or item['quality'] not in ('S', 'Z')
                    or item.get('detail_prices') or item_key(item) in self.inspected_items):
                continue
            entry = index.get((item['category'], item['quality'], tuple(sorted((item['width'], item['height'])))))
            if entry is not None and entry[2] > entry[0]:
                candidates.append((entry[2] - entry[0], item))
        return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None

    def sent(self, command: Command, now: float) -> None:
        if command.name == '关闭已有线索':
            self.clue_panel_close = (command.token[0], now)
        if command.name == SETTLEMENT_ACTIONS[0]:
            self.skipped_reveals.add(command.token[0])
        elif command.name == SETTLEMENT_ACTIONS[1]:
            self.exited_settlements.add(command.token[0])
        elif command.name == LOOT_ACTIONS[0]:
            self.loot_next_sent = command.token[0], now
        if command.token == self.recent:
            self.attempts += 1
        else:
            self.attempts = 1
        self.recent, self.last_send = command.token, now
        if command.name in {'匹配', '准备'}:
            self.awaiting_match = True
            self.returned_lobby_at = None
            if command.name == '匹配':
                self.entry_token, self.queue_seen = command.token, False
                self.ready_sent, self.ready_point = False, None
                # A cancelled queue and the next attempt can share a journal ID.
                self.recovery_buttons.discard((command.token[0], 'room_error'))
            else:
                self.queue_seen = True
                self.ready_sent = True
        if command.inspect_item is not None:
            self.detail_request = command
            self.detail_opened_at = now
            self.detail_seen = False
            self.inspected_items.add(command.inspect_item)
        if command.spend_once:
            self.paid.add(command.token)
        if command.name == '购买线索':
            if command.token[8]:
                match, rnd, slot = command.token[0], command.token[1], command.token[4]
                self.claimed_free_slots.add((match, rnd, slot))
                if command.token[9] == '佩洛伊斯':
                    self.perlois_free_claims[match] = self.perlois_free_claims.get(match, 0) + 1
            else:
                self.purchase_quota_used[command.token[:2]] = command.token[7]
        elif command.name == '竞价线索':
            self.clue_offer[command.token[:2]] = command.token[4:7]
        if command.final_bid:
            self.rejection_watch = None
            self.last_submitted_slot[command.token[0]] = command.final_bid.remaining_bids
        if command.leading_draft:
            self.last_leading_draft = command.leading_draft
            self.leading_sent_at = now
            self.trailing_observation = None
            self.trailing_retry_sent = False
        elif command.name in {'调高出价', '调高大档出价', '调低出价'} and self.last_leading_draft:
            if (command.token[0], command.token[4]) == (self.last_leading_draft.match_id, self.last_leading_draft.before):
                self.trailing_retry_sent = True
        if command.final_bid and self.final_bid_strategy == 'one_shot':
            self.one_shot_submitted.add(command.token[0])
        if command.name == '确定角色':
            self.confirmed_skill = self.pending_skill
        elif command.name == '打开角色选择':
            self.role_checks += 1
            self.confirmed_skill = None
        elif command.token[2] == 'INTERRUPT':
            self.dismissed_interrupt = command.token[4]
            action = command.token[7]
            if action in ('reconnect','room_error'):
                self.recovery_buttons.add((command.token[0],action))
            if action == 'room_error':
                # Keep the entry token for awaiting_lobby_transition to verify the
                # wallet before releasing a paid request. Never ready the stale room.
                self.room_ack_at = now
                self.ready_point = None
                if command.token[4] != '对局已结束' and (
                    (self.awaiting_match and self.entry_token is None)
                    or (self.match_started is not None and self.match_started[0] not in self.settled)
                ):
                    self.stop_reason = f'「{command.token[4]}」本局入场或结算仍待核对，已停止自动匹配。'
            elif action == 'keep_loot':
                self.stop_reason = '已请求返回物品选择，请手动确认本局带出的藏品。'
        elif command.name == '确认出价过低提示':
            self.low_notice_sent = True
        elif command.name == '确认获得':
            self.claimed_rewards.add((command.token[0], command.token[4], command.token[5]))
        if command.early_request:
            self.pending_early = replace(command.early_request, opened_at=now)
        elif command.early_dialog and command.early_dialog[0] == 'confirm' and self.pending_early:
            self.pending_early = replace(self.pending_early, submitted_at=now)
            self.early_disabled_match = command.token[0]
            self.early_debit_request = self.pending_early
            self.early_debit_reads = 0
        elif (command.spend_once or command.final_bid) and not (command.name == '购买线索' and command.token[8]):
            # 此后发生其他支付，无法再把新的钱包差额单独归因给抢拍。
            self.early_debit_request = None
