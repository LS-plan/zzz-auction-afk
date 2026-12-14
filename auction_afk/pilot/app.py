from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from time import monotonic, perf_counter_ns, sleep, strftime
from ..frame_share import FramePublisher
from typing import TYPE_CHECKING, Any

import yaml
import win32gui
from one_dragon.base.geometry.point import Point
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from one_dragon.utils.i18_utils import get_default_lang, gt
from one_dragon.utils.log_utils import log
from zzz_od.application.zzz_application import ZApplication

from .. import const
from .advice import (CATALOG_BID_BASIS, CLUE_FLOOR_BASIS, FINAL_CONFIRM_SECONDS, LIVE_PHASES, MatchMemory,
                     early_confirmation_is_worthwhile, final_bid_cap, local_advice, public_hud_final, valid_venue_quote)
from .automation import (FINAL_CONFIRM_POINT, FINAL_SMALL_RAISE_POINT, LOOT_ACTIONS, SETTLEMENT_ACTIONS,
                         AuctionCycle, Command, FinalSubmission)
from .clue_results import EN_TEXT as CLUE_RESULT_EN_TEXT
from .clue_results import ClueResultTracker
from .cursor import release_hover, session_active
from .role_clues import reward_from_receipt
from .predictor_link import PredictorLink
from .release_predictor import start_in_background
from .entry import EnterAuctionEvent
from .hybrid_policy import hybrid_assessment
from .host_recovery import HostRecovery
from .item_artwork import ItemArtworkIndex
from .item_details import resolve_item
from .journal import MatchJournal
from .reader import ScreenReader, normalized_frame
from .settings import ENTRY_FEES, config_for, save_setting
from .valuation_overlay import OverlayEstimate, ValuationOverlay
from .venue_learning import current_prediction, evidence_key, prediction_cap, resume_training, review_prediction, update_after_match

if TYPE_CHECKING:
    from cv2.typing import MatLike
    from one_dragon.base.operation.operation_base import OperationResult
    from zzz_od.context.zzz_context import ZContext


ASSETS = Path(__file__).parent / 'assets'
ACTION_LABELS = {'BUY_CLUE': '购买线索', 'BID_CLUE': '竞拍线索', 'BID_FINAL': '最终出价',
                 'CONTINUE': '继续', 'EARLY_AUCTION': '提前竞拍', 'WAIT': '等待', 'PASS': '跳过', 'REVIEW': '复盘'}


def auction_log(message: str, *, source: str | None = None, level: int = logging.INFO) -> None:
    label = f'拍卖大亨 · {source}' if source else '拍卖大亨'
    log.log(level, f'[{strftime("%H:%M:%S")}] 【{label}】{message}', stacklevel=2)


def format_duration(seconds: float) -> str:
    hours, rest = divmod(max(0, int(seconds)), 3600)
    minutes, seconds_left = divmod(rest, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds_left:02d}'


def snapshot_signature(snapshot: dict[str, Any]) -> str:
    relevant = {key: value for key, value in snapshot.items() if key not in ('request_id', 'seconds_left')}
    return json.dumps(relevant, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def read_final_recheck(controller, reader, expected_draft):
    """Allow the last adjustment to render before deciding whether another click is safe."""
    attempts = 3 if expected_draft is not None else 1
    for attempt in range(attempts):
        if attempt:
            sleep(.035)
        _, frame = controller.screenshot()
        quote = reader.read_final_submission(frame) if frame is not None else None
        if (not quote or quote.get('pending_bid') == expected_draft or (quote.get('seconds_left') or 0) < 1
                or (expected_draft is not None and (quote.get('minimum_bid') or 0) > expected_draft)):
            return quote
    return quote


def display_text(advice: dict[str, Any]) -> str:
    action = ACTION_LABELS[advice['action']]
    slot = advice['clue_slot']
    if slot:
        action += f'第 {slot} 张'
    value = advice['amount']
    cap = advice['max_amount']
    if value is not None:
        action += f' {value:,}'
    if cap is not None:
        action += f'，上限 {cap:,}'
    return f'{action}｜{advice["reason"]}'


class _HudNodeProxy:
    """包装 OneDragon 的 NodeStateProxy，仅替换顶部 HUD 展示的节点名而不改动状态机边表。"""

    def __init__(self, proxy: Any, label: str) -> None:
        self._proxy = proxy
        self._label = label

    @property
    def name(self) -> str:
        return self._label

    def __getattr__(self, item: str) -> Any:
        return getattr(self._proxy, item)


def concise_hud_action(
    snapshot: dict[str, Any],
    advice: dict[str, Any] | None = None,
    command: Command | None = None,
) -> str:
    """生成顶部状态栏显示的简洁精炼行为文本（4～10字）。"""
    if command is not None and command.name:
        if command.final_bid is not None:
            bid_val = getattr(command.final_bid, 'value', None)
            return f'终拍出价 {bid_val // 10_000}w' if isinstance(bid_val, int) and bid_val >= 10_000 else '终拍出价'
        return command.name[:12]
    phase = snapshot.get('phase') or 'UNCERTAIN'
    rnd = snapshot.get('round')
    r_prefix = f'R{rnd} ' if isinstance(rnd, int) and 1 <= rnd <= 4 else ''
    act = (advice or {}).get('action')

    if phase == 'AUCTION_HUB':
        return '进入拍卖大亨'
    if phase == 'LOBBY':
        return '大厅匹配'
    if phase == 'CHARACTER_SELECT':
        return '选择角色'
    if phase == 'MATCHING':
        return '匹配中'
    if phase == 'MATCH_READY':
        return '确认准备'
    if phase == 'WAITING_FOR_START':
        return '等待开局'
    if phase == 'CLUE_PURCHASE':
        return f'{r_prefix}买线索' if act == 'BUY_CLUE' else f'{r_prefix}跳过买卡' if act == 'CONTINUE' else f'{r_prefix}选线索'
    if phase == 'PUBLIC_CLUE':
        return f'{r_prefix}公共线索'
    if phase == 'CLUE_AUCTION':
        if snapshot.get('leading_clue') is not None:
            return f'{r_prefix}线索领先'
        return f'{r_prefix}拍线索' if act == 'BID_CLUE' else f'{r_prefix}跳过竞拍' if act == 'PASS' else f'{r_prefix}线索竞拍'
    if phase in {'EARLY_TRANSITION', 'EARLY_STAGE'}:
        return '进入抢拍'
    if phase == 'FINAL_BID_TOO_LOW':
        return '确认出价过低'
    if phase == 'FINAL_AUCTION':
        final = snapshot.get('final_auction') or {}
        if final.get('is_leading'):
            return '终拍领先'
        if act == 'BID_FINAL':
            val = (advice or {}).get('amount')
            return f'终拍出价 {val // 10_000}w' if isinstance(val, int) and val >= 10_000 else '终拍出价'
        if act == 'PASS':
            return '终拍放弃'
        sec = snapshot.get('seconds_left')
        return f'终拍待机({sec}s)' if isinstance(sec, int) else '终拍待机'
    if phase == 'SETTLEMENT':
        return '结算核对'
    if phase == 'LOOT_SELECTION':
        return '藏品带出'
    if phase == 'LOOT_CONFIRM':
        return '确认收获'
    return '等待画面'


class AuctionAdvisorApp(ZApplication):
    # 让 OneDragon 顶部状态栏跳过「指令[ 拍卖大亨助手 ]」，只展示「运行中 | 当前动作」
    display_name: str = '-'

    def __init__(self, ctx: ZContext, data_dir: Path, predictor_dir: str = '') -> None:
        super().__init__(ctx=ctx, app_id=const.APP_ID, op_name=const.APP_NAME)
        self.predictor_dir = predictor_dir
        self.data_dir: Path = data_dir
        self.training_root = data_dir / 'venue-predictor'
        self.cursor_after_click = None
        self.training_evidence = None
        self.training_repeats = 0
        self.memory: MatchMemory = MatchMemory()
        self.reader: ScreenReader | None = None
        self.predictor_link = PredictorLink(predictor_dir)
        self.sidecar_startup = None
        self._publisher = None
        self.active_signature: str | None = None
        self.status_text: str = ''
        self.hud_action_text: str = ''
        self.waiting_for_game: bool = False
        self.status_signature: tuple[str, str] | None = None
        self.settings: dict[str, Any] = {}
        self.cycle: AuctionCycle | None = None
        self.journal = MatchJournal(self.data_dir / 'matches')
        self.stage_since = 0.0
        self.recovery_attempted = False
        self.reward_context: tuple[str, float] | None = None
        self.unscoped_reward_saved = False
        self.stage_key: tuple[Any, ...] | None = None
        self.opening_bids: dict[int, int] = {}
        self.run_started = 0.0
        self.early_notice: tuple[str, str] | None = None
        self.settings_logged_for: str | None = None
        self.logged_clue_match_id: str | None = None
        self.logged_clue_ids: set[str] = set()
        self.last_match_valuation: tuple[str, int] | None = None
        self.pending_box_value: tuple[str, int, int] | None = None
        self.logged_valuation_matches: set[str] = set()
        self.valuation_overlay: ValuationOverlay | None = None
        self.overlay_match_id: str | None = None
        self.overlay_estimate: OverlayEstimate | None = None
        self.overlay_bid_cap: int | None = None
        self.artwork_index: ItemArtworkIndex | None = None
        self.clue_results = ClueResultTracker()
        self.host_recovery = HostRecovery()
        self.unsettled_return = None

    @property
    def current_execution_desc(self) -> str:
        return self.status_text

    @property
    def current_node(self) -> Any:
        proxy = super().current_node
        if (
            self.hud_action_text
            and self._current_node is not None
            and self._current_node.cn == '读取画面并给出建议'
        ):
            return _HudNodeProxy(proxy, self.hud_action_text)
        return proxy

    @operation_node(name='初始化拍卖助手', is_start_node=True, screenshot_before_round=False)
    def setup(self) -> OperationRoundResult:
        self.run_started = monotonic()
        self.memory = MatchMemory()
        self.clue_results = ClueResultTracker()
        self.host_recovery = HostRecovery()
        self.unsettled_return = None
        self.active_signature = self.status_signature = None
        self.status_text = self.hud_action_text = ''
        self.waiting_for_game = False
        self.cursor_after_click = None
        self.training_evidence = None
        self.training_repeats = 0
        self.reward_context = None
        self.unscoped_reward_saved = False
        self.early_notice = None
        self.settings_logged_for = None
        self.logged_clue_match_id = None
        self.logged_clue_ids.clear()
        self.last_match_valuation = None
        self.pending_box_value = None
        self.logged_valuation_matches.clear()
        self.overlay_match_id = None
        self.overlay_estimate = None
        self.overlay_bid_cap = None
        self.journal = MatchJournal(self.data_dir / 'matches')
        self.stage_key = None
        self.bankroll_data_count = None
        try:
            self.settings = config_for(self.data_dir)
        except (ValueError, OSError, yaml.YAMLError):
            return self.round_fail('领拍助手配置无法读取')
        if self.sidecar_startup is not None:
            self.sidecar_startup.set()
        self.sidecar_startup = None
        if self.settings['independent_hud']:
            self.sidecar_startup = start_in_background(self.predictor_dir, auction_log)
        if self.settings['venue_predictor']:
            resume_training(self.training_root, self.data_dir / 'matches', self.settings, auction_log)
        self.reader = ScreenReader(self.ctx.ocr, ASSETS / 'glyphs',
                                   read_bankroll=self.settings['automatic'] and self.settings['venue'] == 'bankroll')
        self.artwork_index = ItemArtworkIndex(self.data_dir / 'item-artwork')
        self.journal.artwork = self.artwork_index
        self.cycle = AuctionCycle(self.settings) if self.settings['automatic'] else None
        self.opening_bids = dict(self.settings['opening_bids'])
        self.previous_opening_quote = None
        if self.cycle:
            loss_text = f'，止损上限 {self.cycle.max_total_loss:,}' if self.cycle.max_total_loss else ''
            role = f'使用角色{self.cycle.target}' if self.cycle.target else '沿用当前角色'
            auction_log(f'自动运行，目标 {self.cycle.limit or "不限"} 局{loss_text}，{role}。')
        else:
            auction_log('正在观察，建议显示在悬浮日志和应用运行日志。')
        if self.settings['decision_mode'] == 'lie_flat':
            auction_log('决策模式为躺平，按场次设置匹配，跳过买卡、抢拍及所有出价。')
        else:
            auction_log('使用本地限价策略。')
        return self.round_success()

    @node_from(from_name='初始化拍卖助手')
    @operation_node(name='进入拍卖活动页面', screenshot_before_round=False)
    def ensure_auction_screen(self) -> OperationRoundResult:
        if not self.game_is_foreground():
            return self.wait_for_game()
        assert self.reader is not None
        _, frame = self.ctx.controller.screenshot()
        if frame is not None:
            try:
                observed = self.reader.read(frame)
                if observed['phase'] == 'REWARD_NOTICE':
                    if (observed.get('auction_currency') is True and observed.get('lobby_reward') is True
                            and observed.get('confirm')):
                        return self.round_success('已识别拍卖大厅每日奖励')
                    self.save_unscoped_reward(frame)
                    return self.round_wait('通用获得弹窗来源未确认，等待手动处理', wait_round_time=0.7)
                if (observed['phase'] not in {'UNCERTAIN', 'AUCTION_HUB'}
                        or observed.get('panel') in {'RECORD', 'TABLE', 'ITEM_DETAILS'}):
                    return self.round_success('已在匹配大厅或已有拍卖对局')
            except ValueError:
                pass
        if (frame is not None and (host := self.host_recovery.handle(
                self, frame, self.game_is_foreground, allow_click=self.cycle is not None)) is not None):
            return host
        auction_log('正在通过迷宫诡域进入拍卖大亨匹配大厅。')
        result = EnterAuctionEvent(self.ctx, self.reader, self.game_is_foreground).execute()
        if not result.success:
            return self.round_fail(result.status or '未能自动进入拍卖活动页面')
        auction_log('已进入拍卖活动页面，开始拍卖大亨流程。')
        return self.round_success()

    def save_unscoped_reward(self, frame) -> None:
        if self.unscoped_reward_saved:
            return
        self.unscoped_reward_saved = True
        self.journal.observe({'phase':'UNCERTAIN', 'round':self.memory.round, 'match_id':self.memory.match_id,
                              'reason':'未能关联拍卖大厅或结算的获得弹窗'}, frame, force=True)

    def scope_reward_notice(self, state: dict[str, Any], now: float) -> dict[str, Any]:
        phase = state['phase']
        if phase in {'SETTLEMENT','LOOT_SELECTION'}:
            self.reward_context = self.memory.match_id, now
        elif phase == 'REWARD_NOTICE':
            proof = self.reward_context
            if (state.get('auction_currency') is True and proof and proof[0] == self.memory.match_id
                    and now - proof[1] <= 12 and not self.unscoped_reward_saved):
                return state | {'phase':'LOOT_CONFIRM', 'reward_kind':'settlement'}
            # The lobby is already visible underneath post-match conversion too.
            if state.get('auction_currency') is True and state.get('lobby_reward') is True:
                self.unscoped_reward_saved = False
                return state | {'phase':'LOOT_CONFIRM', 'reward_kind':'daily_lobby'}
            return state | {'phase':'UNCERTAIN', 'unscoped_reward':True}
        elif phase != 'UNCERTAIN' and not (phase == 'INTERRUPT' and state.get('loot_confirm')):
            # An unselected-loot confirmation precedes the actual coin notice.
            self.reward_context = None
        if phase != 'UNCERTAIN':
            self.unscoped_reward_saved = False
        return state

    @node_from(from_name='进入拍卖活动页面')
    @operation_node(name='读取画面并给出建议', mute=True, screenshot_before_round=False)
    def observe(self) -> OperationRoundResult:
        assert self.reader is not None
        start = monotonic()
        if not self.game_is_foreground():
            return self.wait_for_game()
        capture_ns = perf_counter_ns()
        _, frame = self.ctx.controller.screenshot()
        if not self.game_is_foreground():
            return self.wait_for_game()
        self.waiting_for_game = False
        raw = {'phase': 'UNCERTAIN'}
        if frame is not None:
            session = self.sidecar_startup
            if (getattr(self, '_publisher', None) is None and session is not None
                    and isinstance(getattr(session, 'frame_health', None), dict)):
                self._publisher = FramePublisher.connect(session.frame_health, session.client.base_url)
                session.frame_health = None
            if getattr(self, '_publisher', None) is not None:
                self._publisher.publish(self.ctx.controller, frame, capture_ns)
            try:
                raw = self.reader.read(frame)
            except ValueError:
                pass
        raw = self.scope_reward_notice(raw, start)
        if self.cycle and frame is not None:
            interrupted = self.guard_unsettled_return(raw, frame, start)
            if interrupted is not None:
                return interrupted
        if (raw['phase'] == 'UNCERTAIN' and not raw.get('panel') and not raw.get('unscoped_reward')
                and frame is not None and self.stage_key and start - self.stage_since >= 2):
            active = bool(self.cycle and (self.cycle.awaiting_match or (
                self.cycle.match_started and self.cycle.match_started[0] not in self.cycle.settled)))
            if (host := self.host_recovery.handle(self, frame, self.game_is_foreground, unfinished=active,
                                                 allow_click=self.cycle is not None)) is not None:
                self.hud_action_text = self.status_text = host.status
                if active and host.is_fail and self.journal.directory:
                    self.journal.write('interrupted_match', {'reason':host.status})
                return host
        elif raw['phase'] != 'UNCERTAIN':
            self.host_recovery.current = None
        cursor_parked = False
        if self.cursor_after_click:
            point, released_at = self.cursor_after_click
            age = monotonic() - released_at
            if age >= 0.14:
                self.cursor_after_click = None
                if (self.settings['automatic'] and self.ctx.run_context.is_context_running and age <= 2.5
                        and release_hover(self.ctx.controller, point, raw, self.game_is_foreground)):
                    self.journal.write('cursor_move', {'phase': raw['phase'], 'reason': '离开上次点击控件'})
                    if raw.get('panel') or raw['phase'] not in LIVE_PHASES:
                        return self.round_wait(wait_round_time=0.05)
                    cursor_parked = True
        if raw.get('unscoped_reward'):
            self.save_unscoped_reward(frame)
            self.status_text = self.hud_action_text = '通用获得弹窗来源未确认，等待手动处理'
            return self.round_wait(wait_round_time=0.7)
        if self.cycle:
            if (raw['phase'] in LIVE_PHASES and self.cycle.recent
                    and self.cycle.recent[3] == SETTLEMENT_ACTIONS[1]
                    and start - self.cycle.last_send < 8):
                self.hud_action_text = '结算已确认，等待大厅画面'
                return self.round_wait(wait_round_time=0.4)
            if self.cycle.awaiting_lobby_transition(raw, start):
                if self.cycle.stop_reason:
                    return self.round_fail(self.cycle.stop_reason)
                self.status_text = self.hud_action_text = self.cycle.lobby_wait
                return self.round_wait(wait_round_time=0.4)
            self.cycle.track_item_details(raw, self.memory.match_id, self.memory.round, start)
        if self.artwork_index is not None and frame is not None and (board := raw.get('board')):
            if not raw.get('panel'):
                self.artwork_index.identify(frame, board)
        venue_fee = ENTRY_FEES.get(self.memory.confirmed_venue)
        if self.memory.venue_conflict or self.memory.entry_fee != venue_fee:
            venue_fee = None
        starting_bid = self.opening_bids.get(venue_fee)
        quote = raw.get('final_auction') or {}
        draft = quote.get('pending_bid')
        observation = None
        if (starting_bid is not None and raw.get('phase') == 'FINAL_AUCTION'
                and valid_venue_quote({'venue_confirmed': True, 'venue': self.memory.confirmed_venue}, quote)
                and quote.get('highest_bid') == 0 and quote.get('own_bid') == 0
                and quote.get('remaining_bids') == 5 and type(draft) is int and draft > starting_bid):
            observation = (self.memory.match_id, venue_fee, draft)
            if observation == self.previous_opening_quote:
                self.opening_bids[venue_fee] = draft
                try:
                    save_setting(self.data_dir / 'observed-opening-bids.yml', str(venue_fee), draft)
                except (OSError, ValueError, yaml.YAMLError):
                    auction_log('本轮已提高抢拍预留，保存同场预留失败。')
        self.previous_opening_quote = observation
        early = raw.get('early_auction')
        if early:
            if self.settings['allow_early'] and starting_bid is not None:
                early['starting_bid'] = starting_bid
                early['covered_trial'] = self.settings['early_covered_trial']
            if self.cycle and self.cycle.early_disabled_match == self.memory.match_id:
                early['available'] = False
        safe_limits = self.settings['limits']
        snapshot = self.memory.update(raw, safe_limits, self.settings['valuation_ratio'],
                                      decision_mode=self.settings['decision_mode'],
                                      valuation_source=self.settings['valuation_source'],
                                      final_bid_strategy=self.settings['final_bid_strategy'])
        if transaction := raw.get('transaction'):
            snapshot['transaction'] = transaction
        if snapshot['phase'] == 'FINAL_AUCTION' and snapshot['valuation_source'] == 'mixed' and self.settings['independent_hud']:
            snapshot['hud_required'] = True
        if self.sidecar_startup is not None:
            self.sidecar_startup.observe(snapshot, frame, start, raw)
            if snapshot['phase'] == 'FINAL_AUCTION' and (reading := self.sidecar_startup.final_reading(snapshot)):
                snapshot['hud_final_reading'] = reading
            if snapshot['valuation_source'] == 'mixed' and snapshot['phase'] == 'FINAL_AUCTION':
                estimate = self.sidecar_startup.final_estimate(snapshot)
                if snapshot.get('venue') == '大众场' and self.sidecar_startup.online:
                    snapshot['hud_public_enabled'] = True
                    snapshot['hud_final_interval'] = estimate
                elif type(estimate) is int:
                    snapshot['hud_final_value'] = estimate
        key = evidence_key(snapshot) if self.settings['venue_predictor'] else None
        self.training_repeats = self.training_repeats + 1 if key and key == self.training_evidence else int(bool(key))
        self.training_evidence = key
        prediction = current_prediction(self.training_root, snapshot) if self.training_repeats >= 2 else None
        if prediction:
            snapshot['venue_prediction'] = prediction
        if snapshot['phase'] == 'FINAL_AUCTION' and (prediction or snapshot.get('hud_required') or snapshot.get('hud_final_value') or public_hud_final(snapshot)):
            snapshot['allowed_actions'] = ['WAIT']
            self.memory._allow(snapshot)
        self.update_valuation_overlay(snapshot)
        reference = snapshot.get('ui_reference') or {}
        if (snapshot['phase'] not in {'SETTLEMENT', 'LOOT_SELECTION', 'LOOT_CONFIRM'}
                and type(reference.get('low')) is int):
            self.last_match_valuation = (snapshot['match_id'], reference['low'])
        self.record_valuation_accuracy(snapshot, raw)
        signature = snapshot_signature(snapshot)
        changed = signature != self.active_signature
        self.active_signature = signature
        choice = review_prediction(snapshot, local_advice(snapshot), prediction)
        if (choice.get('action') == 'BID_CLUE' and self.cycle
                and not self.cycle.can_offer_clue(raw, snapshot['match_id'], snapshot['round'])):
            choice = dict(choice, action='WAIT', amount=None, clue_slot=None, max_amount=None,
                          reason='等待上一笔线索报价的领先或被反超回执。')
        if (self.settings['predictor_review'] and not self.settings['venue_predictor']
                and not public_hud_final(snapshot) and choice.get('action') == 'BID_FINAL'):
            choice = self.predictor_link.review(snapshot, choice)
        if not self.settings['allow_early'] and choice.get('action') == 'EARLY_AUCTION':
            choice = dict(choice, action='WAIT', amount=None, reason='未启用付费抢拍')
        self.hud_action_text = concise_hud_action(snapshot, choice)
        source = f"{prediction['venue']}模型" if prediction and prediction['status'] == 'active' else '本地'
        if public_hud_final(snapshot):
            source = '大众场 HUD 动态限价'
        if self.settings['decision_mode'] == 'lie_flat':
            source = '躺平'
        now = monotonic()
        bid_progress = (
            (raw.get('final_auction') or {}).get('highest_bid') if raw['phase'] == 'FINAL_AUCTION'
            else tuple(c.get('next_bid') for c in raw.get('clue_candidates') or ()) if raw['phase'] == 'CLUE_AUCTION'
            else None
        )
        stage_key = (raw['phase'], snapshot['match_id'], snapshot['round'], raw.get('panel'), bid_progress)
        if stage_key != self.stage_key:
            self.stage_key, self.stage_since = stage_key, now
            self.recovery_attempted = False
        try:
            closing = bool(snapshot['phase'] == 'LOBBY' and self.cycle and self.cycle.should_stop())
            if changed or snapshot.get('transaction') or self.training_repeats == 2 or self.journal.needs_opening_wallet(snapshot):
                if snapshot['phase'] == 'LOBBY' and self.journal.match_id and self.cycle and self.journal.match_id in self.cycle.settled:
                    self.journal.write('return_lobby', {'completed': self.cycle.count})
                    self.journal.observe(snapshot | {'match_id': self.journal.match_id}, frame)
                if not closing:
                    # Manual play still needs the last lobby wallet to prove which venue was entered.
                    record_lobby = (self.settings['venue_predictor'] and raw['phase'] == 'LOBBY'
                                    and raw.get('match_point') is not None and raw.get('entry_fee') is not None)
                    self.journal.observe(snapshot, frame, force=record_lobby)
            answer = self.journal.record_box_answer(snapshot, frame)
            if answer is not None:
                actual = answer['settlement']['box_value']
                value = f'盲盒价值 {actual:,}' if actual is not None else '金额待核对'
                auction_log(f"已保存盲盒答案｜{value}｜识别到 {answer['board']['item_count']} 件藏品")
                if (self.settings['venue_predictor'] and answer['settlement_status'] == 'verified'
                        and self.journal.directory is not None):
                    # A complete board may follow the first verified monetary receipt.
                    update_after_match(self.training_root, self.journal.directory, self.settings, auction_log,
                                       refresh_receipt=True)
            self.record_new_clue_valuation(snapshot)
            self.record_clue_results(snapshot)
            if detail := snapshot.get('resolved_item_detail'):
                if self.artwork_index is not None and frame is not None:
                    item = resolve_item(raw['board'], detail, raw.get('item_detail_target'))
                    if item is not None:
                        self.artwork_index.learn(frame, item, detail)
                prices = detail['prices']
                value_text = f'{prices[0]:,}' if len(prices) == 1 else f'{prices[0]:,}～{prices[-1]:,}'
                auction_log(f"藏品详情｜第 {detail['row']} 行第 {detail['col']} 列，{detail['category']}，{value_text}")
                self.journal.write('item_detail', detail)
            self.record_early_auction(snapshot)
            if not closing and self.publish(choice, source) and self.journal.directory:
                self.journal.write('decision', {'source': source, 'advice': choice})
            result = self.run_cycle(raw, snapshot, choice, now, frame, cursor_parked=cursor_parked)
            if result is not None:
                return result
        except OSError as exc:
            auction_log(f'拍卖回放写入失败（{type(exc).__name__}）', level=logging.ERROR)
            return self.round_fail('无法写入拍卖对局记录')
        if self.cycle and raw['phase'] in LIVE_PHASES and not raw.get('panel'):
            return self.round_wait(wait_round_time=0.10 if raw['phase'] == 'FINAL_AUCTION' else 0.15)
        return self.round_wait(wait_round_time=max(0.05, 0.65 - (monotonic() - start)))

    def guard_unsettled_return(self, raw, frame, now):
        cycle = self.cycle
        started = cycle.match_started
        if (not started or started[0] in cycle.settled or raw['phase'] not in {'LOBBY', 'AUCTION_HUB'}
                or raw.get('panel')):
            self.unsettled_return = None
            return None
        if self.unsettled_return is None:
            self.unsettled_return = now
        if now - self.unsettled_return < 2:
            return self.round_wait('对局尚未结算，正在复核返回大厅的画面', wait_round_time=0.4)
        reason = '本局没有结算记录，已返回大厅或活动中枢。请核对本局后再匹配。'
        self.journal.observe({'phase':raw['phase'], 'match_id':started[0], 'round':self.memory.round,
                              'venue':raw.get('venue'), 'reason':reason}, frame, force=True)
        self.journal.write('interrupted_match', {'reason':reason})
        return self.round_fail(reason)

    def update_valuation_overlay(self, snapshot: dict[str, Any]) -> None:
        phase = snapshot['phase']
        if (snapshot.get('cell_mean_evidence') or {}).get('status') == 'conflict':
            self.overlay_estimate = self.overlay_bid_cap = None
            if self.valuation_overlay is not None:
                self.valuation_overlay.updated.emit(False, None, None)
            return
        if phase not in LIVE_PHASES:
            if phase in {'UNCERTAIN', 'ROUND_TRANSITION', 'EARLY_TRANSITION', 'EARLY_STAGE', 'FINAL_BID_TOO_LOW'} or self.overlay_match_id is None:
                return
            self.overlay_match_id = None
            self.overlay_estimate = None
            self.overlay_bid_cap = None
            if self.valuation_overlay is not None:
                self.valuation_overlay.updated.emit(False, None, None)
            return

        if self.overlay_match_id != snapshot['match_id']:
            self.overlay_match_id = snapshot['match_id']
            self.overlay_estimate = None
            self.overlay_bid_cap = None
        prediction = snapshot.get('venue_prediction')
        if public_hud_final(snapshot) and (interval := snapshot.get('hud_final_interval')):
            self.overlay_estimate = OverlayEstimate(*interval, '大众场 HUD · 80% 预测区间')
        elif prediction:
            label = '参与限价' if prediction['status'] == 'active' else '观察'
            self.overlay_estimate = OverlayEstimate(None, prediction['predicted_value'], None,
                                                   f"{prediction['venue']}预测 · {label}")
        elif (snapshot.get('valuation_source') == 'hybrid' or snapshot.get('decision_mode') == 'hybrid_rl') and (assessed := hybrid_assessment(snapshot)):
            catalog = snapshot.get('independent_valuation') or {}
            ui_ref = snapshot.get('ui_reference') or {}
            pred = assessed['predicted_value']
            if assessed['exact_override']:
                low, high, label = pred, pred, '混合模型'
            else:
                low = catalog.get('low') if isinstance(catalog.get('low'), int) else (
                    ui_ref.get('low') if isinstance(ui_ref.get('low'), int) else pred
                )
                high = catalog.get('catalog_maximum') if isinstance(catalog.get('catalog_maximum'), int) else (
                    catalog.get('high') if isinstance(catalog.get('high'), int) else (
                        ui_ref.get('high') if isinstance(ui_ref.get('high'), int) else None
                    )
                )
                label = '混合模型'
            self.overlay_estimate = OverlayEstimate(low, pred, high, label)
        elif selected := snapshot.get('bid_valuation'):
            basis = selected['basis']
            if basis == CATALOG_BID_BASIS:
                catalog = snapshot['independent_valuation']
                label = '图鉴估值'
                self.overlay_estimate = OverlayEstimate(selected['low'], catalog.get('average'),
                                                        catalog.get('catalog_maximum'), label)
            else:
                high = None if basis == CLUE_FLOOR_BASIS else selected['high']
                self.overlay_estimate = OverlayEstimate(selected['low'], None, high, basis)
        elif snapshot['decision_mode'] == 'lie_flat' and (reference := snapshot.get('ui_reference')):
            low, high = reference.get('low'), reference.get('high')
            if type(low) is int and type(high) is int and 0 <= low <= high:
                self.overlay_estimate = OverlayEstimate(low, None, high, '界面参考估值')
        if not snapshot.get('panel'):
            cap = final_bid_cap(snapshot)
            model_cap = prediction_cap(snapshot, prediction)
            if cap is not None and model_cap is not None:
                cap = min(cap, model_cap)
            self.overlay_bid_cap = max(cap, 0) if cap is not None else None

        if self.valuation_overlay is None:
            self.valuation_overlay = ValuationOverlay.create()
        if self.valuation_overlay is not None:
            self.valuation_overlay.updated.emit(True, self.overlay_estimate, self.overlay_bid_cap)

    def record_clue_results(self, snapshot: dict[str, Any]) -> None:
        def translate(text: str) -> str:
            localized = gt(text)
            return CLUE_RESULT_EN_TEXT.get(text, text) if localized == text and get_default_lang() == 'en' else localized

        for event in self.clue_results.update(snapshot):
            round_id, kind = event['round'], event['kind']
            if bonus := reward_from_receipt(snapshot, kind):
                event['role_reward'] = bonus
            if kind == 'auction_empty':
                text = '第 {round} 回合未拍得线索' if event['auction_observed'] else '第 {round} 回合抢拍阶段未显示获拍线索'
                message = translate(text).format(round=round_id)
            else:
                action = translate('已购买线索' if kind == 'purchase' else '已拍得线索')
                slot = (translate('第 {slot} 张').format(slot=event['slot']) if event['slot'] is not None
                        else translate('原卡位待核对'))
                description = event['description'] or translate('线索文字待核对')
                price = f"{event['price']:,}" if event['price'] is not None else translate('价格待核对')
                message = translate('第 {round} 回合{action}｜{slot}｜{description}｜{price}').format(
                    round=round_id, action=action, slot=slot, description=description, price=price,
                )
            auction_log(message)
            self.journal.write('clue_result', event)

    def record_new_clue_valuation(self, snapshot: dict[str, Any]) -> None:
        match_id = snapshot['match_id']
        if self.logged_clue_match_id != match_id:
            self.logged_clue_match_id = match_id
            self.logged_clue_ids.clear()
        facts = snapshot.get('confirmed_clues', [])
        new_facts = [fact for fact in facts if fact.get('id') not in self.logged_clue_ids]
        self.logged_clue_ids.update(fact['id'] for fact in new_facts if fact.get('id'))
        if not new_facts:
            return
        metric_names = {'total_value': '总价值', 'total_cells': '总占格数', 'avg_per_cell': '格均价',
                        'count': '总件数', 'avg_per_item': '单件均价', 'highest_quality': '最高品质',
                        'category_revealed': '整类已揭示'}
        labels = []
        for fact in new_facts:
            scope = fact.get('qualifier') or ('全仓' if fact.get('scope') == 'all' else fact.get('scope', '线索'))
            metric = metric_names.get(fact.get('metric'), fact.get('metric', '线索'))
            labels.append(f"{fact.get('source', '线索')}·{scope}{metric}")
        reference = snapshot.get('ui_reference') or {}
        if type(reference.get('low')) is int and type(reference.get('high')) is int:
            estimate_text = f"参考估值 {reference['low']:,}～{reference['high']:,}"
        else:
            estimate_text = '左上角参考估值区间暂未识别'
        if independent := snapshot.get('independent_valuation'):
            if average := independent.get('average'):
                estimate_text += f"｜图鉴估值最低 {independent['low']:,}，去高价均值 {average:,}"
            else:
                estimate_text += f"｜独立估值 {independent['low']:,}～{independent['high']:,}"
            if independent.get('candidate_gaps'):
                estimate_text += f"（雅的金红候选 {len(independent['candidate_gaps'])} 格）"
        round_text = f"第 {snapshot['round']} 回合" if snapshot.get('round') is not None else '本局'
        auction_log(f"{round_text}获得新线索（{'、'.join(labels)}）｜{estimate_text}")
        self.journal.write('valuation_update', {'round': snapshot.get('round'), 'new_clues': new_facts,
                                                'ui_reference': reference,
                                                'independent_valuation': snapshot.get('independent_valuation')})

    def record_valuation_accuracy(self, snapshot: dict[str, Any], raw: dict[str, Any]) -> None:
        """在结算页比较稳定识别到的真实箱值与当局最后一次预估下限。"""
        match_id = snapshot['match_id']
        if snapshot['phase'] != 'SETTLEMENT' or match_id in self.logged_valuation_matches:
            return
        settlement = raw.get('settlement') or {}
        actual = settlement.get('box_value')
        if type(actual) is not int:
            self.pending_box_value = None
            return
        pending = self.pending_box_value
        if pending and pending[:2] == (match_id, actual):
            repeats = pending[2] + 1
        else:
            repeats = 1
        self.pending_box_value = (match_id, actual, repeats)
        if repeats < 2:
            return

        estimate_low = (self.last_match_valuation[1]
                        if self.last_match_valuation and self.last_match_valuation[0] == match_id else None)
        multiple = actual / estimate_low if estimate_low is not None and estimate_low > 0 else None
        if multiple is not None:
            text = f'结算估值复盘｜黑盒实际价值 {actual:,} / 预估下限 {estimate_low:,} = {multiple:.2f} 倍'
        elif estimate_low == 0:
            text = f'结算估值复盘｜黑盒实际价值 {actual:,}，预估下限为 0，无法计算比例'
        else:
            text = f'结算估值复盘｜黑盒实际价值 {actual:,}，预估下限不可用，比例待核对'
        auction_log(text)
        self.journal.write('valuation_accuracy', {'actual_box_value': actual,
                                                  'valuation_floor': estimate_low, 'multiple': multiple})
        self.logged_valuation_matches.add(match_id)
        self.pending_box_value = None

    def record_early_auction(self, snapshot: dict[str, Any]) -> None:
        phase = snapshot['phase']
        if not snapshot['early_final'] or phase not in {'EARLY_TRANSITION', 'EARLY_STAGE', 'FINAL_AUCTION'}:
            return
        match_id, round_id = snapshot['match_id'], snapshot['round']
        stage = snapshot.get('early_stage', {})
        initiator, seat = stage.get('initiator', 'unknown'), stage.get('seat')
        prior = self.early_notice
        if prior and prior[0] == match_id and (prior[1] != 'unknown' or initiator == 'unknown'):
            return
        round_text = f'第 {round_id} 回合｜' if round_id is not None else ''
        if initiator == 'other':
            player = f'其他玩家（{seat}P）' if seat is not None else '其他玩家'
            message = f'检测到{player}发起提前竞拍，即将进入终拍。'
        elif initiator == 'self':
            message = '检测到本方发起提前竞拍，即将进入终拍。'
        elif phase == 'FINAL_AUCTION':
            message = '已提前进入终拍，抢拍者待确认。'
        else:
            message = '检测到提前竞拍，即将进入终拍，正在确认抢拍者。'
        self.early_notice = (match_id, initiator)
        auction_log(round_text + message)
        detection = {'EARLY_TRANSITION': 'banner', 'EARLY_STAGE': 'stage', 'FINAL_AUCTION': 'round_skip'}[phase]
        event = {'round': round_id, 'initiator': initiator, 'seat': seat, 'detection': detection}
        if bonus := reward_from_receipt(snapshot, 'early_auction_detected', initiator):
            event['role_reward'] = bonus
        self.journal.write('early_auction_detected', event)

    def run_cycle(self, raw: dict[str, Any], snapshot: dict[str, Any], choice: dict[str, Any], now: float,
                  frame: MatLike | None, *, cursor_parked: bool = False) -> OperationRoundResult | None:
        cycle = self.cycle
        if cycle is None:
            return None
        if cycle.bankroll_mode and raw['phase'] == 'LOBBY' and self.bankroll_data_count != cycle.count:
            cycle.bankroll_prices = self.journal.recent_hammer_prices()
            self.bankroll_data_count = cycle.count
        if receipt := cycle.observe_early_debit(raw, snapshot['match_id']):
            self.journal.write('early_fee_confirmed', receipt)
            auction_log(f"抢拍费已核对扣款 {receipt['fee']:,}，本局投入 {receipt['spent_after']:,}。")
        if snapshot['phase'] in LIVE_PHASES and (not snapshot.get('venue_confirmed') or snapshot.get('venue_conflict') or (
                cycle.venue != 'follow' and cycle.venue != snapshot.get('venue'))):
            return self.round_fail('当前对局场次无法与设置核对，已停止本局自动操作。')
        if self.journal.needs_opening_wallet(snapshot) and (snapshot.get('ui_spent') == 0 or choice.get('action') == 'BUY_CLUE'):
            self.hud_action_text = '正在核对首轮购买前余额'
            return self.round_wait(wait_round_time=0.2)
        before = cycle.count
        known_before = cycle.known_net_count
        audit = self.journal.saved_audit or {}
        if raw['phase'] == 'SETTLEMENT' and audit.get('match_id') == snapshot['match_id'] and audit.get('status') == 'mismatch':
            raw = raw | {'settlement_audit_mismatch': True}
        if raw['phase'] == 'LOBBY' and cycle.should_stop() and now - self.stage_since < 0.8:
            return self.round_wait(wait_round_time=0.25)
        command = cycle.command(raw, snapshot, choice, now)
        # Parking the pointer can change a hovered control. Dispatch only operations that take another
        # screenshot and verify their actual target before clicking. Other operations wait for a new frame.
        if cursor_parked and command and command.name not in {
                '继续', '购买线索', '竞价线索', '发起提前竞拍', '确认出价', '领先预调出价',
                '调高大档出价', '调高出价', '调低出价', '确认获得', *LOOT_ACTIONS}:
            command = None
        if (command and self.settings['venue_predictor'] and not public_hud_final(snapshot) and raw['phase'] == 'FINAL_AUCTION'
                and self.training_repeats < 2 and (command.final_bid or command.leading_draft
                or command.name in {'调高大档出价', '调高出价', '调低出价'})):
            self.hud_action_text = '等待连续两帧确认本场估值区间'
            command = None
        if command is not None:
            self.hud_action_text = concise_hud_action(snapshot, choice, command)
        if cycle.recovery_note:
            auction_log(cycle.recovery_note, level=logging.WARNING)
            self.journal.write('recovery', {'round': snapshot['round'], 'phase': raw['phase'], 'reason': cycle.recovery_note})
            cycle.recovery_note = None
        if cycle.count != before:
            match = cycle.last_result
            assert match is not None
            duration = '待核对' if match.duration_seconds is None else format_duration(match.duration_seconds)
            income = '待核对' if match.personal_net is None else f'{match.personal_net:+,}'
            auction_log(f'第 {cycle.count} 局结算｜耗时 {duration}｜个人净收益 {income}')
            self.journal.write('completed_match', {'count': cycle.count, 'duration_seconds': match.duration_seconds,
                                                   'settlement': raw.get('settlement') if match.personal_net is not None else None})
        elif cycle.known_net_count > known_before:
            auction_log(f'第 {cycle.count} 局补录个人净收益 {cycle.last_result.personal_net:+,}')
            self.journal.write('completed_match_correction', {'count': cycle.count, 'settlement': raw.get('settlement')})
        if cycle.completed:
            self.log_run_summary(cycle, now)
            return self.round_success(cycle.completion_reason or f'已完成 {cycle.count} 局并返回大厅')
        if cycle.stop_reason:
            return self.round_fail(cycle.stop_reason)
        if (command and command.name == SETTLEMENT_ACTIONS[1] and self.sidecar_startup is not None
                and snapshot.get('venue_confirmed') and not snapshot.get('venue_conflict')
                and cycle.settlement_seen and cycle.settlement_seen[0] == snapshot['match_id']):
            value = (raw.get('settlement') or {}).get('box_value')
            sync = self.sidecar_startup.settlement_status(
                snapshot['match_id'], snapshot['venue'], value, now, raw.get('settlement'))
            if sync == 'pending':
                self.hud_action_text = '等待独立预测器核对当前箱值'
                return self.round_wait(wait_round_time=0.35)
            if sync:
                native_id = self.sidecar_startup.settlement_link
                self.journal.write('sidecar_settlement_sync', {'result':sync,'box_value':value,
                                                             'venue':snapshot['venue'],
                                                             'match_id':snapshot['match_id'], 'native_match_id':native_id})
                if native_id and self.settings['venue_predictor'] and self.journal.directory is not None:
                    update_after_match(self.training_root, self.journal.directory, self.settings, auction_log,
                                       refresh_receipt=True)
        if command and self.ctx.run_context.is_context_running:
            if self.journal.match_id != snapshot['match_id'] or self.journal.directory is None:
                self.journal.observe(snapshot, frame, force=True)
            if self.settings_logged_for != snapshot['match_id']:
                mode = self.settings['decision_mode']
                self.journal.write('run_settings', {'valuation_ratio': self.settings['valuation_ratio'], 'limits': self.settings['limits'],
                                                     'valuation_source': self.settings['valuation_source'],
                                                     'final_bid_strategy': self.settings['final_bid_strategy'],
                                                     'decision_mode': mode})
                self.settings_logged_for = snapshot['match_id']
            self.send_command(command, snapshot, cursor_parked=cursor_parked)
        phase = raw['phase']
        if phase == 'LOOT_SELECTION' and not command:
            self.status_text = '请选择本局要带出的藏品，然后点击下一步'
            self.hud_action_text = '等待手动选择藏品'
            return None
        if phase in {'LOBBY', 'CHARACTER_SELECT'} and cycle.lobby_wait:
            if self.status_text != cycle.lobby_wait:
                auction_log(cycle.lobby_wait)
            self.status_text = self.hud_action_text = cycle.lobby_wait
        if phase == 'EARLY_CONFIRM' and now - self.stage_since > 10:
            return self.round_fail('抢拍确认框未能关闭，已停止点击以避免重复扣费')
        if (phase == 'UNCERTAIN' and not raw.get('panel') and now - self.stage_since > 10
                and not self.recovery_attempted and not cycle.awaiting_match
                and (cycle.match_started is None or cycle.match_started[0] in cycle.settled)):
            self.recovery_attempted = True
            self.status_text = self.hud_action_text = '重新识别大世界、快捷手册和活动入口'
            result = EnterAuctionEvent(self.ctx, self.reader, self.game_is_foreground).execute()
            self.journal.write('navigation_recovery', {'success':result.success, 'status':result.status})
            return None
        max_wait = (
            180 if phase in {'MATCHING', 'WAITING_FOR_START'} or cycle.recent and cycle.recent[3:4] in {('匹配',), ('准备',)}
            else 100 if phase == 'SETTLEMENT'
            else 90 if phase in {'FINAL_AUCTION', 'CLUE_AUCTION'}
            else 42
        )
        if now - self.stage_since > max_wait:
            reason = cycle.lobby_wait if phase in {'LOBBY','CHARACTER_SELECT'} else raw.get('notice')
            return self.round_fail(f'拍卖画面长时间未推进（{reason or phase}），已暂停点击')
        return None

    def log_run_summary(self, cycle: AuctionCycle, now: float) -> None:
        duration = round(now - self.run_started, 3)
        missing = cycle.count - cycle.known_net_count
        income_text = f'总净收益 {cycle.total_net:+,}'
        if missing:
            income_text = (f'已读净收益合计 {cycle.total_net:+,}' if cycle.known_net_count else '总净收益待核对')
            income_text += f'（{missing} 局收益待核对）'
        self.status_text = f'已完成 {cycle.count} 局｜总耗时 {format_duration(duration)}｜{income_text}'
        auction_log(self.status_text)
        self.journal.write('run_summary', {'completed_matches': cycle.count, 'duration_seconds': duration,
                                           'total_net': None if missing else cycle.total_net,
                                           'known_net': cycle.total_net if cycle.known_net_count else None,
                                           'missing_net_count': missing})

    def send_command(self, command: Command, snapshot: dict[str, Any], *, cursor_parked: bool = False,
                     expected_draft: int | None = None) -> None:
        controller = self.ctx.controller
        if (not self.settings['automatic'] or not self.cycle or not self.ctx.run_context.is_context_running
                or not self.game_is_foreground()):
            return
        if command.final_bid or command.leading_draft or command.name in {'调高大档出价', '调高出价', '调低出价'}:
            if (command.token[:2] != (self.memory.match_id, snapshot['round'])
                    or snapshot['match_id'] != self.memory.match_id or self.memory.venue_conflict
                    or snapshot.get('venue') != self.memory.confirmed_venue
                    or snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict')):
                return
        if command.name == '最低出价' or (command.final_bid is not None) != (command.name == '确认出价'):
            return
        if command.final_bid and (command.point != FINAL_CONFIRM_POINT or command.drag_from is not None):
            return
        draft = command.leading_draft
        if (draft is not None) != (command.name == '领先预调出价'):
            return
        if draft and (command.point != FINAL_SMALL_RAISE_POINT or command.drag_from or command.spend_once
                      or command.token[0] != draft.match_id or self.memory.match_id != draft.match_id
                      or self.memory.confirmed_venue != draft.venue or self.memory.venue_conflict):
            return
        if command.spend_once and command.token in self.cycle.paid:
            return
        if command.final_bid and command.final_bid.remaining_bids >= self.cycle.last_submitted_slot.get(command.token[0], 6):
            return
        checked_at = monotonic()
        fresh_seconds = None
        adjustment_count = 1
        point_to_click = command.point
        explicit_final_rejection = False
        verified_reward = False
        if self.cycle.lie_flat and (command.spend_once or command.final_bid or command.early_request):
            return
        if command.name == '继续':
            assert self.reader is not None
            _, frame = controller.screenshot()
            try:
                fresh_seconds = self.reader.read_continue_seconds(frame, command.token[2], command.token[1]) if frame is not None else None
            except ValueError:
                return
            if fresh_seconds is None:
                return
        if command.inspect_item is not None:
            assert self.reader is not None
            _, frame = controller.screenshot()
            try:
                valid = frame is not None and self.reader.can_inspect_item(
                    frame, command.token[2], command.token[1], command.inspect_item,
                )
            except ValueError:
                valid = False
            if not valid or not self.game_is_foreground():
                return
        adjustment = {'调高大档出价': ('large_raise_button', 'large_step'),
                      '调高出价': ('small_raise_button', 'step'), '调低出价': ('lower_button', 'step')}.get(command.name)
        if adjustment:
            assert self.reader is not None
            try:
                live = read_final_recheck(controller, self.reader, expected_draft)
            except ValueError:
                live = None
            prior = snapshot.get('final_auction') or {}
            pending, target, wallet = command.token[4:7]
            button, increment = adjustment
            checked = snapshot
            if snapshot.get('hud_required'):
                estimate = self.sidecar_startup.final_estimate(snapshot)
                if not estimate:
                    return
                key = 'hud_final_interval' if public_hud_final(snapshot) else 'hud_final_value'
                checked = snapshot | {key: estimate}
            cap = final_bid_cap(checked)
            if (not live or not valid_venue_quote(snapshot, live) or cap is None or target > cap
                    or live.get(button) is not True or live.get('is_leading') is not False
                    or type(live.get('remaining_bids')) is not int or not 1 <= live['remaining_bids'] <= 5
                    or live['remaining_bids'] != prior.get('remaining_bids')
                    or type(live.get('highest_bid')) is not int or type(live.get('minimum_bid')) is not int
                    or type(prior.get('highest_bid')) is not int or live['highest_bid'] < prior['highest_bid']
                    or target <= live['highest_bid'] or target < live['minimum_bid']
                    or live.get('pending_bid') != pending or live.get('balance') != wallet or target > wallet
                    or live.get('step') != prior.get('step') or live.get(increment) != prior.get(increment) or not live.get(increment)
                    or live.get('ui_spent') != snapshot.get('ui_spent') or not self.game_is_foreground()
                    or not self.cycle.can_retry_after_outbid(live, snapshot, monotonic())):
                return
            fresh_seconds = live.get('seconds_left') or 0
            change = -live[increment] if command.name == '调低出价' else live[increment]
            gap = target - pending
            if (public_hud_final(snapshot) and 2 <= fresh_seconds <= FINAL_CONFIRM_SECONDS
                    and gap * change > 0 and gap % change == 0):
                adjustment_count = min(5, gap // change)
        if command.final_bid or draft:
            assert self.reader is not None
            try:
                live = read_final_recheck(controller, self.reader, expected_draft) if self.game_is_foreground() else None
            except ValueError:
                live = None
            if not live or not self.game_is_foreground() or (command.final_bid and not command.final_bid.matches(live, snapshot)):
                self.journal.write('click', {'name': command.name, 'token': command.token, 'sent': False,
                                             'reason': '终拍报价、余额或按钮状态需要重读'})
                return
            if draft and (live.get('balance') != draft.balance or (live.get('seconds_left') or 0) < 2
                          or type(snapshot.get('ui_spent')) is not int or live.get('ui_spent') != snapshot['ui_spent']
                          or type(snapshot.get('spent_this_match')) is not int or snapshot['spent_this_match'] < snapshot['ui_spent']
                          or (not public_hud_final(snapshot) and live.get('ui_reference') != snapshot.get('ui_reference'))):
                return
            checked = snapshot | {'balance': live['balance'], 'ui_reference': live.get('ui_reference'),
                                  'spent_this_match': snapshot['spent_this_match'] + live['ui_spent'] - snapshot['ui_spent']}
            if self.settings.get('venue_predictor') or snapshot.get('hud_final_value') or public_hud_final(snapshot):
                if self.settings.get('venue_predictor') and not public_hud_final(snapshot):
                    prediction = current_prediction(self.training_root, checked)
                    prior = snapshot.get('venue_prediction') or {}
                    if prior.get('status') == 'active' and (not prior.get('model_id')
                            or (prediction or {}).get('model_id') != prior['model_id']
                            or (prediction or {}).get('status') != 'active' or prediction_cap(checked, prediction) is None):
                        return
                    checked['venue_prediction'] = prediction
                if public_hud_final(snapshot):
                    checked['hud_final_interval'] = self.sidecar_startup.final_estimate(checked)
                    if not checked['hud_final_interval']:
                        return
                elif snapshot.get('hud_final_value'):
                    checked['hud_final_value'] = self.sidecar_startup.final_estimate(checked)
                    if not checked['hud_final_value']:
                        return
                cap = final_bid_cap(checked)
                if command.final_bid and (cap is None or command.final_bid.value > cap):
                    return
            if (command.final_bid and snapshot.get('final_bid_strategy') in {'gradual','one_shot'}
                    and live['seconds_left'] > FINAL_CONFIRM_SECONDS
                    and not early_confirmation_is_worthwhile(checked, live, command.final_bid.value, final_bid_cap(checked))):
                return
            if draft and self.cycle.leading_draft(live, checked) != draft:
                return
            fresh_seconds = live['seconds_left']
        if command.name in {'购买线索', '竞价线索', '发起提前竞拍', '匹配'}:
            assert self.reader is not None
            _, frame = controller.screenshot()
            recheck = False
            if command.name == '购买线索':
                recheck = command.token[4]
            elif command.name == '发起提前竞拍':
                recheck = 'early'
            elif command.name == '竞价线索':
                previous_card = self.cycle.prior_clue_card(snapshot, *command.token[:2])
                recheck = command.token[4], previous_card.get('slot')
            try:
                fresh = self.reader.read(frame, payment_recheck=recheck) if frame is not None else {}
            except ValueError:
                return
            if fresh.get('phase') != command.token[2] or fresh.get('panel'):
                return
            if command.name == '匹配':
                point_to_click = self.cycle.lobby_match_point(fresh, *command.token[4:7])
                if self.cycle.awaiting_match or not point_to_click:
                    return
            else:
                if not command.token[1] or fresh.get('round') != command.token[1]:
                    return
                fresh_seconds = fresh.get('seconds_left') or 0
                if command.early_request:
                    request = command.early_request
                    if (not self.settings['allow_early'] or not fresh.get('early_auction', {}).get('available')
                            or fresh['early_auction'].get('fee') != request.fee
                            or fresh.get('ui_reference') != snapshot.get('ui_reference')
                            or fresh.get('balance') != request.balance or fresh.get('ui_spent') != request.spent):
                        return
                else:
                    slot, value, description, purchases = command.token[4:8]
                    field = 'price' if command.name == '购买线索' else 'next_bid'
                    card = next((c for c in fresh.get('clue_candidates', []) if c['slot'] == slot), {})
                    fresh_price = card.get(field)
                    if field == 'next_bid' and fresh_price != value:
                        checked_card = next((c for c in snapshot.get('clue_candidates', []) if c['slot'] == slot), {})
                        cap = checked_card.get('clue_cap')
                        leader = card.get('leading_bid')
                        step = checked_card.get('opening_price')
                        if (type(fresh_price) is not int or type(cap) is not int or not value < fresh_price <= cap
                                or type(leader) is not int or type(step) is not int or step <= 0
                                or leader + step != fresh_price
                                or not description or command.token[:5] + (fresh_price,) + command.token[6:] in self.cycle.paid):
                            return
                        value = fresh_price
                        command = replace(command, token=command.token[:5] + (value,) + command.token[6:])
                    if (not card.get('available') or card.get('description') != description or fresh_price != value
                            or (field == 'price' and value == 0 and card.get('free_claim') is not True)
                            or type(fresh.get('balance')) is not int or value > fresh['balance']
                            or fresh['balance'] != snapshot.get('balance')
                            or (value > 0 and (type(fresh.get('ui_spent')) is not int
                                or fresh['ui_spent'] != snapshot.get('ui_spent')))
                            or (field == 'price' and fresh.get('remaining_purchases') != purchases)
                            or (field == 'next_bid' and not self.cycle.can_offer_clue(
                                fresh, command.token[0], command.token[1]))):
                        return
        if command.token[2] == 'LOBBY' and command.name.startswith('选择'):
            _, frame = controller.screenshot()
            try:
                fresh = self.reader.read(frame) if frame is not None else {}
            except ValueError:
                return
            previous, target = command.token[4:6]
            if (self.cycle.lobby_selection(fresh) != previous or self.cycle.venue != target or target == previous
                    or (self.cycle.bankroll_mode and self.cycle.bankroll_target(fresh) != target)
                    or target in (fresh.get('locked_venues') or ()) or self.cycle.awaiting_match):
                return
            point_to_click = (fresh.get('venue_buttons') or {}).get(target)
            if not point_to_click or max(abs(a-b) for a,b in zip(command.point, point_to_click)) > 6:
                return
        if command.name in SETTLEMENT_ACTIONS:
            _, frame = controller.screenshot()
            try:
                fresh = self.reader.read(frame) if frame is not None else {}
            except ValueError:
                return
            point_to_click = self.cycle.settlement_click_point(command, fresh)
            if not point_to_click:
                return
        if command.name == '确认获得':
            if (command.token[2] != 'LOOT_CONFIRM'
                    or (command.token[0], *command.token[4:6]) in self.cycle.claimed_rewards):
                return
            _, frame = controller.screenshot()
            try:
                state = self.reader.read(frame) if frame is not None else {}
            except ValueError:
                return
            if state.get('phase') != 'REWARD_NOTICE':
                return
            reward = self.scope_reward_notice(state, monotonic())
            if (reward['phase'] != 'LOOT_CONFIRM' or not reward.get('confirm')
                    or (reward.get('reward_kind', 'settlement'), reward.get('reward_amount')) != command.token[4:6]
                    or max(abs(a-b) for a,b in zip(command.point, reward['confirm'])) > 8):
                return
            point_to_click = reward['confirm']
            verified_reward = True
        if (command.token[2] in {'CHARACTER_SELECT','INTERRUPT','VENUE_LOCKED','FINAL_BID_TOO_LOW','LOOT_SELECTION'}
                or command.name == '打开角色选择'):
            _, frame = controller.screenshot()
            try:
                fresh = self.reader.read(frame) if frame is not None else {}
            except ValueError:
                return
            point_to_click = self.cycle.refreshed_control(command, fresh, monotonic())
            if not point_to_click:
                return
            if command.name == '确认出价过低提示' and self.cycle.rejection_watch is not None:
                message = self.reader.line(normalized_frame(frame), (700, 510, 1220, 585))
                text = ''.join(message.split()).replace('，', '').replace(',', '')
                explicit_final_rejection = text.rstrip('。.!！') in ('出价过低请按最新价格重新出价','出价过低请按照最新价格重新出价')
        if command.name == '准备':
            _, frame = controller.screenshot()
            try:
                ready = self.reader.read(frame) if frame is not None else {}
            except ValueError:
                return
            fresh_point = ready.get('ready_point')
            if (self.cycle.ready_sent or not self.cycle.ready_venue_matches(ready) or not fresh_point
                    or max(abs(a-b) for a,b in zip(command.point, fresh_point)) > 6):
                return
            point_to_click = fresh_point
        if command.early_dialog:
            assert self.reader is not None
            button, payment = command.early_dialog
            _, frame = controller.screenshot()
            try:
                live = self.reader.read_early_confirm(frame) if frame is not None and self.game_is_foreground() else None
            except ValueError:
                live = None
            fresh_point = live.get(button) if live and (payment is None or payment == live.get('payment')) else None
            if not fresh_point or not self.game_is_foreground():
                self.journal.write('click', {'name': command.name, 'token': command.token, 'sent': False,
                                             'reason': '抢拍弹窗已变化，等待重新识别'})
                return
            point_to_click = fresh_point
        if not verified_reward and command.token[2] not in {'INTERRUPT','EARLY_CONFIRM','FINAL_BID_TOO_LOW','VENUE_LOCKED'}:
            # A prompt can land during the preceding OCR or model checks. This final
            # pixel-only read also protects fixed-position clue-panel and transition clicks.
            _, guard_frame = controller.screenshot()
            try:
                if guard_frame is None or self.reader.blocks_background_click(guard_frame):
                    self.journal.write('click', {'name':command.name,'token':command.token,'sent':False,
                                                 'reason':'提交前出现游戏提示或未能取得画面'})
                    return
                if command.name in {'打开已有线索','关闭已有线索','读取线索表格','读取线索记录'}:
                    expected = command.token[4] if command.name == '关闭已有线索' else None
                    if not self.reader.clue_panel_control_is_current(guard_frame,command.name,command.token[2],expected):
                        self.journal.write('click', {'name':command.name,'token':command.token,'sent':False,
                                                     'reason':'线索面板控件已变化，等待稳定画面'})
                        return
            except ValueError:
                return
        elapsed = monotonic() - checked_at
        if (not self.ctx.run_context.is_context_running or not self.game_is_foreground()
                or (fresh_seconds is not None and (elapsed >= 4 or elapsed + 0.4 >= fresh_seconds))):
            return
        # A lost OS receipt must not repeat a payment or turn a reveal skip into an exit.
        reserved = bool(command.spend_once or draft or command.early_request or verified_reward
                        or command.name in (*SETTLEMENT_ACTIONS, *LOOT_ACTIONS)
                        or command.name in {'匹配', '准备','关闭已有线索'} or command.token[2] in {'INTERRUPT','FINAL_BID_TOO_LOW'})
        if command.early_dialog and command.early_dialog[0] == 'confirm' and self.cycle.pending_early:
            if self.cycle.pending_early.covered_trial:
                if not self.settings['early_covered_trial']:
                    return
                try:
                    save_setting(self.data_dir / 'settings.yml', 'early_covered_trial', False)
                except (OSError, ValueError, yaml.YAMLError):
                    self.cycle.abandon_early(command.token[0], '未能保存单次试抢的消耗状态，取消付款。')
                    return
                self.settings['early_covered_trial'] = False
        # A foreground OneDragon false return precedes dispatch. Background false can
        # also mean that mouse-down was sent before an error, so reserve it conservatively.
        known_foreground_bid = ((command.final_bid is not None or command.name == '竞价线索')
                                and getattr(controller, 'background_mode', None) is False)
        if reserved and not known_foreground_bid:
            self.cycle.sent(command, monotonic())
        x, y = point_to_click
        point = Point(x - 1, y - 31)
        dispatched_at = monotonic()
        success = True
        clicks_sent = 0
        if command.drag_from:
            sx, sy = command.drag_from
            controller.drag_to(point, start=Point(sx - 1, sy - 31), duration=0.35)
        else:
            try:
                for i in range(adjustment_count):
                    if i and (monotonic() - dispatched_at >= .38 or not self.ctx.run_context.is_context_running
                              or not self.game_is_foreground()):
                        break
                    success = controller.click(point, press_time=0.045)
                    if not success:
                        break
                    clicks_sent += 1
            except Exception:
                if reserved and known_foreground_bid:
                    self.cycle.sent(command, monotonic())
                raise
        if reserved and known_foreground_bid and success is not False:
            self.cycle.sent(command, monotonic())
        event = {'name': command.name, 'point': point_to_click, 'token': command.token, 'sent': bool(success),
                 'after_cursor_park': cursor_parked, 'validation_ms': round(elapsed * 1000),
                 'input_ms': round(1000 * (monotonic() - dispatched_at))}
        if command.final_bid:
            event['amount'] = command.final_bid.value
            if public_hud_final(checked):
                event.update(hud_interval=checked['hud_final_interval'], bid_cap=cap, bid_balance=live['balance'],
                             hard_cap=checked['limits']['max_final_bid'], seconds_left=fresh_seconds,
                             highest_bid=live['highest_bid'], minimum_bid=live['minimum_bid'])
        elif draft:
            event.update(venue=draft.venue, highest_bid=draft.highest, remaining_bids=draft.remaining,
                         step=draft.step, draft_before=draft.before, expected_draft=draft.before + draft.step,
                         draft_target=draft.target)
        elif command.name in {'购买线索', '竞价线索'}:
            event['amount'] = command.token[5]
        elif adjustment:
            event.update(draft_before=pending, draft_target=target, adjustment_count=clicks_sent)
        elif command.early_dialog and command.early_dialog[0] == 'confirm':
            event['amount'] = command.early_dialog[1]
        self.journal.write('click', event)
        if success:
            if companion := getattr(self,'sidecar_startup',None):
                companion.sent(command.token[0], command.name)
            if (command.token[2] == 'INTERRUPT' and command.token[7] == 'room_error'
                    and self.cycle.stop_reason and self.journal.directory):
                self.journal.write('interrupted_match', {'match_id': command.token[0],
                                                         'reason': self.cycle.stop_reason, 'notice': command.token[4]})
            self.cursor_after_click = (point, monotonic())
            assert self.cycle is not None
            if command.final_bid:
                self.cycle.watch_dispatched_final(command, live, snapshot, monotonic())
            elif explicit_final_rejection:
                self.cycle.dismissed_final_rejection(command.token, monotonic())
            if command.name in {'购买线索', '竞价线索'}:
                self.clue_results.sent(command.token, snapshot)
            if not reserved:
                self.cycle.sent(command, monotonic())
            if command.name == LOOT_ACTIONS[1] or (verified_reward and command.token[4] == 'settlement'):
                self.reward_context = command.token[0], monotonic()
            if command.early_dialog and command.early_dialog[0] == 'confirm':
                auction_log(f"抢拍付款已提交 {command.early_dialog[1]:,}，等待扣款与发起席位回执。")
            else:
                auction_log(f'{command.name} {command.final_bid.value:,}' if command.final_bid else command.name)
            if adjustment and snapshot.get('final_bid_strategy') in {'gradual','one_shot'}:
                expected = pending + change * clicks_sent
                hud_draft = {'expected_draft': expected} if public_hud_final(snapshot) else {}
                if 1 <= fresh_seconds <= FINAL_CONFIRM_SECONDS and expected == target:
                    # The fixed amount still needs a new screenshot and the normal payment guard.
                    submission = FinalSubmission(target, live['highest_bid'], live['remaining_bids'], live['step'])
                    token = (*command.token[:3], '提交终拍出价', target, submission.highest_bid, submission.remaining_bids)
                    self.send_command(Command('确认出价', FINAL_CONFIRM_POINT, token, spend_once=True, final_bid=submission),
                                      snapshot, cursor_parked=False, **hud_draft)
                elif not hud_draft and 2 <= fresh_seconds <= FINAL_CONFIRM_SECONDS and expected + change == target:
                    token = (*command.token[:4], expected, target, wallet)
                    self.send_command(replace(command, token=token), snapshot, cursor_parked=False)

    def game_is_foreground(self) -> bool:
        if not session_active():
            return False
        controller = self.ctx.controller
        if not controller.is_game_window_ready:
            return False
        try:
            hwnd = controller.game_win.get_hwnd()
            return bool(hwnd and win32gui.GetForegroundWindow() == hwnd)
        except Exception:
            # Window recreation or a desktop switch can invalidate the handle.
            return False

    def wait_for_game(self) -> OperationRoundResult:
        self.cursor_after_click = None
        if not self.waiting_for_game:
            self.waiting_for_game = True
            self.hud_action_text = '等待游戏窗口'
            self.stage_key = self.active_signature = self.status_signature = None
            self.status_text = '切回《绝区零》后继续拍卖。'
            auction_log(self.status_text)
        return self.round_wait(wait_round_time=0.7)

    def publish(self, advice: dict[str, Any], source: str) -> bool:
        message = display_text(advice)
        signature = (advice['phase'], message)
        if signature == self.status_signature:
            return False
        self.status_signature = signature
        self.status_text = message
        auction_log(message, source=source)
        return True

    def after_operation_done(self, result: OperationResult) -> None:
        if getattr(self, '_publisher', None) is not None:
            self._publisher.close()
            self._publisher = None
        if self.sidecar_startup is not None:
            self.sidecar_startup.set()
            self.sidecar_startup = None
        if self.valuation_overlay is not None:
            self.valuation_overlay.updated.emit(False, None, None)
        super().after_operation_done(result)

    def handle_resume(self) -> None:
        self.active_signature = None
        self.stage_key = None
