"""将当前局的阶段、线索和结算绑定到同一 Windows 会话内的预测器。"""
from collections.abc import Callable
from queue import Empty, Full, Queue

from datetime import datetime, timezone
from math import isfinite
from threading import Event, Thread
from time import monotonic, time
from uuid import uuid4

import numpy as np

from .advice import clue_limit
from .bridge import PilotBridge, compatible, local_windows_session
from .forwarded_clues import ConfirmedClues
from .header_hint import auction_header_signature
from .venue_model import VENUES
from .venue_samples import match_key

FINAL_FORECAST_MAX_AGE = 3.5


def final_forecast(data: dict, context: tuple, now: float) -> tuple | None:
    if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ('state', 'prediction', 'capture')):
        return None
    state = data['state']
    if not isinstance(state.get('pilot108'), dict):
        return None
    hint = state.get('pilot108') or {}
    venue, round_num, start = context
    stamp = state.get('last_updated')
    prediction = data.get('prediction') or {}
    estimate = prediction.get('p10')
    if (data['capture'].get('running') is not True or type(round_num) is not int or not 1 <= round_num <= 4
            or type(state.get('round_num')) is not int or type(hint.get('round')) is not int or state.get('screen_type') != 'board'
            or state.get('phase') not in {'出价阶段', '最终拍卖'} or state.get('round_num') != round_num
            or state.get('venue_confirmed') is not True or state.get('detected_venue') != venue
            or state.get('parse_confidence') != 'high' or state.get('parse_warnings') != []
            or (hint.get('phase'), hint.get('venue'), hint.get('round')) != ('FINAL_AUCTION', venue, round_num)
            or type(stamp) not in (int, float) or not start <= stamp <= now
            or now - stamp > FINAL_FORECAST_MAX_AGE
            or type(estimate) not in (int, float) or not isfinite(estimate) or not 0 < estimate <= 1_000_000_000):
        return None
    if venue not in {v[1] for v in VENUES.values()} or estimate < 1:
        return None
    if venue == 'dazhong':
        bounds = (estimate, prediction.get('median_total'), prediction.get('p90'))
        if (not all(type(value) in (int, float) and isfinite(value) for value in bounds)
                or not 1 <= bounds[0] <= bounds[1] <= bounds[2] <= 1_000_000_000):
            return None
        p10, p50, p90 = map(int, bounds)
        if not 0 < p10 <= p50 <= p90 <= 1_000_000_000:
            return None
        return stamp, (p10, p50, p90)
    return stamp, int(estimate)


class ReleaseSession(Event):
    def __init__(self) -> None:
        super().__init__()
        self.client = PilotBridge()
        self.online = False
        self.profile = None
        self.policy = False
        self.heartbeat = None
        self.reply = None
        self.generation = 0
        self.rush = None
        self.last_match = None
        self.identity_protocol = False
        self.pilot_clues = False
        self.clues = ConfirmedClues()
        self.forecast_inputs: tuple | None = None
        self.forecast_blocked = False
        self.pending_settlement = None
        self.settlement_link = None
        self.settlement_observation = None
        self.source = uuid4().hex
        self.session_id = local_windows_session()
        self.sync = Queue(maxsize=1)
        self.last_sync = 0.0
        self.sequence = 0
        self.last_context = None
        self.action = None
        self.final_context = None
        self.forecast = None

    def connected(self) -> bool:
        return bool(self.online and self.policy and not self.is_set() and self.heartbeat is not None
                    and 0 <= monotonic() - self.heartbeat <= 1.5)

    def accept(self, payload: dict, response: dict, generation: int) -> None:
        if not (response.get('capture') is True and response.get('seq') == payload['seq']):
            self.reply = self.heartbeat = self.rush = None
            return
        self.heartbeat = payload['captured']
        decision = response.get('decision')
        if (not isinstance(decision, dict) or not payload.get('match_key')
                or response.get('match_key') != payload['match_key'] or not decision.get('committed')
                or not decision.get('ready') or decision.get('round_num') != payload['round']):
            self.reply = None
            return
        # 倒计时、解释文案不参与复核。允许相同的决策随下一帧续期。
        fields = {
            'prediction': ('p10', 'median_total', 'p90'),
            'early_auction': ('action', 'rush_cost'),
            'clue_buy': ('action', 'slot', 'text', 'cost'),
            'clue_auction': ('action', 'slot', 'text', 'current_cost', 'safe_auction_cap'),
            'final_bid': ('action', 'walk_away_bid', 'remaining_bid_slots'),
        }
        if any(not isinstance(decision.get(k, {}), dict) for k in fields):
            self.reply = None
            return
        approved = {key: decision.get(key) for key in ('arena', 'phase', 'venue_cap')}
        for key, names in fields.items():
            approved[key] = {name: decision.get(key, {}).get(name) for name in names}
        self.reply = generation, payload, approved

    def decision(self, snapshot: dict) -> dict | None:
        reply = self.reply
        if (not self.connected() or not reply or self.forecast_blocked or snapshot.get('panel')
                or snapshot.get('venue_conflict') or snapshot.get('venue_confirmed') is not True):
            return None
        generation, payload, decision = reply
        arena, venue = VENUES.get(snapshot.get('venue'), (None, None))
        phase = snapshot['phase']
        if (generation != self.generation or payload['match_key'] != match_key(snapshot['match_id'])
                or payload['phase'] != phase or payload['venue'] != venue or payload['round'] != snapshot.get('round')
                or decision.get('arena') != arena or not 0 <= monotonic() - payload['captured'] <= 1.5
                or decision.get('phase') != {'CLUE_PURCHASE': 'CLUE_BUY', 'FINAL_AUCTION': 'FINAL_BID'}.get(phase, phase)):
            return None
        return decision

    def authorize_rush(self, snapshot: dict, fee: int) -> None:
        self.rush = (snapshot['match_id'], snapshot['venue'], snapshot['round'], fee), monotonic()

    def rush_valid(self, snapshot: dict, fee: int) -> bool:
        return bool(self.connected() and self.rush and snapshot.get('venue_confirmed') and not snapshot.get('venue_conflict')
                    and self.rush[0] == (snapshot['match_id'], snapshot['venue'], snapshot['round'], fee)
                    and 0 <= monotonic() - self.rush[1] <= 2.5)

    def sent(self, match: str, action: str) -> None:
        self.action = match, action, monotonic()

    def observe(self, snapshot: dict, frame: np.ndarray | None, captured: float, raw: dict | None = None) -> None:
        """只从 RGB 帧提取标题签名，队列只保留最新一份提示。"""
        if not self.online or not self.identity_protocol or self.is_set() or self.session_id is None or frame is None:
            self.forecast = self.reply = self.heartbeat = self.rush = None
            self.generation += 1
            return
        phase, panel = snapshot['phase'], snapshot.get('panel')
        venue = (VENUES[snapshot['venue']][1] if snapshot.get('venue') in VENUES
                 and snapshot.get('venue_confirmed') is True and not snapshot.get('venue_conflict') else None)
        key = (snapshot['match_id'], venue, snapshot.get('round'))
        recovering = (phase in {'UNCERTAIN', 'FINAL_BID_TOO_LOW'} and self.final_context is not None
                      and self.final_context[:3] == key)
        if not venue or panel or (phase != 'FINAL_AUCTION' and not recovering):
            self.final_context = None
            self.forecast = None
        elif phase == 'FINAL_AUCTION' and (self.final_context is None or self.final_context[:3] != key):
            self.final_context = (*key, time())
            self.forecast = None
        final = snapshot.get('final_auction') or {}
        clue_count = len(snapshot.get('confirmed_clues') or [])
        extra = self.clues.observe(snapshot, raw or {}, captured) if self.pilot_clues else {}
        # 网络轮询可能晚于本帧的撤回。先使旧报价及在途响应失效，不能等下次请求返回。
        if phase == "FINAL_AUCTION" and self.pilot_clues and self.final_context:
            facts = tuple((fact["id"], fact["value"]) for fact in extra.get("regional_clues", ()))
            blocked = bool(self.clues.conflicts or len(facts) != len(self.clues.accepted))
            inputs = key, facts, extra.get("ref_min"), extra.get("ref_max")
            if blocked or self.forecast_blocked or self.forecast_inputs != inputs:
                self.final_context = (*key, time())
                self.forecast = None
            self.forecast_inputs = inputs
            self.forecast_blocked = blocked
        if phase != 'FINAL_AUCTION':
            self.forecast_blocked = False
        cards = tuple((c.get('slot'), c.get('description'), c.get('price'), c.get('next_bid'), c.get('available'))
                      for c in snapshot.get('clue_candidates', ()))
        context = (key, phase, panel, clue_count, final.get('own_bid'), final.get('remaining_bids'), extra,
                   final.get('highest_bid'), snapshot.get('spent_this_match'), cards, snapshot.get('remaining_purchases'))
        if context != self.last_context:
            self.generation += 1
            self.reply = None
        now = monotonic()
        if self.last_context == context and now - self.last_sync < .24:
            return
        self.last_context, self.last_sync = context, now
        self.sequence += 1
        action = self.action[1] if self.action and self.action[0] == snapshot['match_id'] and now-self.action[2] < 3 else None
        payload = dict(session=self.session_id, publisher=self.source, seq=self.sequence, captured=captured,
                       phase=phase, panel=panel if panel in ('TABLE','RECORD','ITEM_DETAILS','CLUE_TRANSITION') else None,
                       venue=venue, round=snapshot.get('round') or None, clue_count=min(clue_count,150),
                       own_bid=final.get('own_bid'), remaining=final.get('remaining_bids'),
                       spend=snapshot.get('spent_this_match'), action=action,
                       signature=auction_header_signature(frame,bgr=False) if venue and not panel else None)
        if self.identity_protocol and venue and snapshot.get('match_id'):
            payload['match_key'] = match_key(snapshot['match_id'])
            payload.update(extra)
        if self.policy:
            payload.update(policy=True, profile=self.profile, highest=final.get('highest_bid'),
                           max_clue_cost=clue_limit(snapshot), seconds=snapshot.get('seconds_left'))
        try:
            self.sync.get_nowait()
        except Empty:
            pass
        try:
            self.sync.put_nowait((self.generation, payload) if self.policy else payload)
        except Full:
            pass

    def final_estimate(self, snapshot: dict) -> int | tuple[int, int, int] | None:
        context = self.final_context
        forecast = self.forecast
        venue = VENUES.get(snapshot.get('venue'))
        if (not self.online or self.is_set() or not self.identity_protocol or self.forecast_blocked
                or snapshot.get('phase') != 'FINAL_AUCTION' or snapshot.get('panel') or not venue
                or snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict')
                or not context or context[:3] != (snapshot['match_id'], venue[1], snapshot.get('round'))
                or not forecast or forecast[0] != context or not 0 <= time() - forecast[1] <= FINAL_FORECAST_MAX_AGE):
            return None
        return forecast[2]

    def final_reading(self, snapshot: dict) -> dict | None:
        """The policy may use p10. The history always displays the actual HUD median."""
        forecast = self.forecast
        if not forecast or len(forecast) < 4 or self.final_estimate(snapshot) is None:
            return None
        interval = forecast[3]
        if not interval:
            return None
        p10, median, p90 = interval
        return dict(match_key=match_key(snapshot['match_id']), p10=p10, median=median, p90=p90,
                    at=datetime.fromtimestamp(forecast[1], timezone.utc).isoformat(timespec='milliseconds'))

    def settlement_status(self, match: str, venue: str, value: int, now: float, settlement: dict | None = None) -> str | None:
        if not self.online or self.is_set() or not match or self.last_match == match or venue not in VENUES:
            return None
        if type(value) is not int or value <= 0:
            return None
        if self.pending_settlement is None or self.pending_settlement[0] != match:
            self.pending_settlement = (match, now, time())
            self.settlement_link = self.settlement_observation = None
        data = self.client._get_json(self.client.state_url + '?view=hud', timeout_sec=0.25) or {}
        if not isinstance(data, dict):
            data = {}
        state = data.get('state') if isinstance(data.get('state'), dict) else {}
        reading = data.get('settlement_live') if isinstance(data.get('settlement_live'), dict) else {}
        updated = state.get('last_updated')
        age = time() - updated if type(updated) in (int, float) else float('inf')
        native_id = 'rec_od_' + match_key(match)
        # 两次独立刷新的账目均须绑定本局。金额相同不能证明是同一局。
        verified = False
        if (self.identity_protocol and data.get('stable_match_receipts') is True
                and 0 <= age <= 4 and updated >= self.pending_settlement[2]
                and state.get('screen_type') == 'debrief' and state.get('venue_confirmed') is True
                and state.get('detected_venue') == VENUES[venue][1]
                and state.get('match_key') == match_key(match) and reading.get('match_id') == native_id
                and isinstance(settlement, dict) and settlement.get('box_value') == value
                and type(state.get('settlement_value')) is int and type(reading.get('blind_box_value')) is int
                and state['settlement_value'] == reading['blind_box_value'] == value
                and reading.get('unfolding') is False and type(settlement.get('won')) is bool
                and reading.get('is_winner') is settlement['won']
                and all(type(row.get(k)) is int for row, k in (
                    (settlement, 'winner_total_cost'), (settlement, 'personal_net'),
                    (reading, 'winner_cost'), (reading, 'my_pnl')))
                and reading['winner_cost'] == settlement['winner_total_cost']
                and reading['my_pnl'] == settlement['personal_net']):
            identity = native_id, venue, value, reading['winner_cost'], reading['my_pnl'], reading['is_winner']
            previous = self.settlement_observation
            if previous and previous[0] == identity and previous[1] < updated:
                self.settlement_link = native_id
                verified = True
            if previous and previous[0] == identity and previous[1] > updated:
                self.settlement_observation = None
            else:
                self.settlement_observation = identity, updated
        else:
            self.settlement_observation = None
        if verified or now - self.pending_settlement[1] >= 8:
            self.last_match = match
            self.pending_settlement = None
            return 'matched' if verified else 'unconfirmed'
        return 'pending'

def bound_forecast(data: dict | None, context: tuple, now: float) -> tuple | None:
    """只采纳采集侧已绑定到当前局的报价，空响应应清除旧缓存。"""
    if not isinstance(data, dict) or not isinstance(data.get("state"), dict):
        return None
    license_info = data.get("license")
    if (data.get("ready") is not True or data.get("frame_stable") is not True
            or data.get("settlement_pending") is not False
            or not isinstance(license_info, dict) or license_info.get("licensed") is not True
            or license_info.get("requires_activation") is not False
            or not isinstance(data.get("prediction"), dict)
            or data["prediction"].get("simulation_stable") is not True
            or data["prediction"].get("parse_warnings")
            or data["state"].get("match_key") != match_key(context[0])):
        return None
    estimate = final_forecast(data, context[1:], now)
    if not estimate:
        return None
    bounds = tuple(data["prediction"].get(k) for k in ("p10", "median_total", "p90"))
    interval = (tuple(map(int, bounds)) if all(type(v) in (int, float) and isfinite(v) for v in bounds)
                and 1 <= bounds[0] <= bounds[1] <= bounds[2] <= 1_000_000_000 else None)
    return context, *estimate, interval


def start_in_background(directory: str, log: Callable[[str], None]) -> ReleaseSession:
    session = ReleaseSession()
    def start() -> None:
        try:
            result = session.client.connect_pilot(directory)
            session.online = bool(result.get('online') and result.get('monitor_running'))
            if not session.is_set():
                if session.online:
                    log('独立预测器采集已连接，HUD 已启动。' if result.get('hud_running') else
                        '独立预测器采集已连接，HUD 未确认启动，请检查当前游戏窗口。')
                else:
                    log('独立预测器未进入采集，请检查安装位置或激活状态。' + str(result.get('detail') or ''))
            if session.online and not session.is_set():
                health = session.client.check_health(timeout_sec=.5) or {}
                if not compatible(health, session.session_id):
                    session.online = False
                    return
                session.identity_protocol = health.get('match_identity_protocol') == 2
                session.pilot_clues = health.get('pilot_clues') is True
                session.policy = health.get('pilot_policy') == 1 and session.identity_protocol and session.pilot_clues
                if not session.policy:
                    session.online = False
                    log('预测器不支持分场决策，已暂停自动匹配与付款。')
                    return
                telemetry = PilotBridge()
                logged = False
                last_forecast_poll = 0.0
                while not session.is_set():
                    try:
                        generation, payload = session.sync.get(timeout=.25)
                    except Empty:
                        continue
                    response = telemetry._post_json(f'{telemetry.base_url}/api/bridge/pilot108',payload,timeout_sec=.8)
                    if not response or response.get('accepted') is not True:
                        session.forecast = session.reply = session.heartbeat = session.rush = None
                        continue
                    session.accept(payload, response, generation)
                    if not logged:
                        log('独立预测器已接收同一会话的阶段与 OCR 区域提示。')
                        logged = True
                    context = session.final_context
                    if (context and session.identity_protocol
                            and payload['phase'] == 'FINAL_AUCTION' and payload['panel'] is None
                            and payload.get('match_key') == match_key(context[0])
                            and (payload['venue'], payload['round']) == context[1:3]
                            and monotonic() - last_forecast_poll >= .5):
                        last_forecast_poll = monotonic()
                        data = telemetry._get_json(telemetry.state_url + '?view=hud', timeout_sec=.25)
                        if session.final_context == context and not session.forecast_blocked:
                            session.forecast = bound_forecast(data, context, time())
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as error:
            session.online = False
            session.forecast = None
            if not session.is_set():
                log(f'独立预测器启动失败：{error}')
    Thread(target=start, name='auction-release-predictor', daemon=True).start()
    return session
