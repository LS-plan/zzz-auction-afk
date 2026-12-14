"""可选的本机终拍复核。默认关闭；外置意见只可收紧本地策略。"""
from __future__ import annotations

import http.client
import json
from math import isfinite
from time import monotonic
from .bridge import PilotBridge, compatible, local_windows_session


def final_bid_ceiling(quote: dict) -> int:
    """所有已下发的限制同时生效，禁止用推荐价代替缺失的放弃线。"""
    limits = [quote.get(k) for k in ("walk_away_bid", "effective_walk_away_bid", "recommended_cap", "model_cap")]
    if "execution_cap" in quote:
        limits.append(quote["execution_cap"])
    return min(limits) if all(type(n) is int and n > 0 for n in limits) else 0


def _wait(advice: dict, reason: str) -> dict:
    return dict(advice, action='WAIT', amount=None, max_amount=None, clue_slot=None,
                reason='预测器复核：' + reason)


class PredictorLink:
    def __init__(self, predictor_dir: str = '') -> None:
        self.retry_after = 0.0
        self.unavailable = ''
        self.predictor_dir = predictor_dir
        self.version_checked_until = 0.0

    def _request(self, payload: dict) -> tuple[int, dict]:
        session = local_windows_session()
        if not compatible(PilotBridge().check_health(), session):
            return 0, {}
        connection = http.client.HTTPConnection('127.0.0.1', 8765, timeout=0.85)
        try:
            connection.request('POST', f'/api/bridge/onedragon?session={session}',
                               body=json.dumps(payload).encode('utf-8'),
                               headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                return response.status, {}
            data = response.read(262145)
            if len(data) > 262144:
                raise ValueError('oversized decision')
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError('invalid response')
            return response.status, value
        finally:
            connection.close()

    def review(self, snapshot: dict, advice: dict) -> dict:
        if snapshot.get('phase') != 'FINAL_AUCTION' or advice.get('action') != 'BID_FINAL':
            return advice
        if snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict') or not snapshot.get('venue'):
            return _wait(advice, '等待确认本局场次。')
        if snapshot['venue'] != '新贵场':
            return advice
        final = snapshot.get('final_auction') or {}
        arena = 'upstart'
        round_no = snapshot.get('round')
        remaining = final.get('remaining_bids')
        highest = final.get('highest_bid')
        if (type(round_no) is not int or not 1 <= round_no <= 4
                or type(remaining) is not int or not 1 <= remaining <= 5
                or type(highest) is not int or highest < 0 or final.get('is_leading') is not False):
            return _wait(advice, '等待场次、回合、剩余次数与榜首。')
        now = monotonic()
        if now < self.retry_after:
            return _wait(advice, self.unavailable)
        if self.predictor_dir and now >= self.version_checked_until:
            mismatch = PilotBridge().configured_release_mismatch(self.predictor_dir)
            now = monotonic()
            if mismatch:
                self.unavailable = mismatch
                self.retry_after = now + 4.0
                return _wait(advice, mismatch)
            self.version_checked_until = now + 30.0
        reference = snapshot.get('ui_reference') or {}
        seconds = snapshot.get('seconds_left')
        if type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0:
            return _wait(advice, '倒计时未确认。')
        payload = {'countdown_sec': seconds, 'source': 'auction_pilot', 'phase': 'FINAL_BID', 'round_num': round_no,
                   'arena': arena, 'highest_bid': highest, 'bid_chances_left': remaining,
                   'is_leading': False, 'request_decision': True, 'risk_profile': 'conservative'}
        for name, number in [('my_bid', final.get('own_bid')), ('ref_min', reference.get('low')),
                             ('ref_max', reference.get('high'))]:
            if type(number) is int and number >= 0:
                payload[name] = number
        try:
            status, result = self._request(payload)
        except (OSError, ValueError, http.client.HTTPException):
            status, result = 0, {}
        if status != 200:
            self.unavailable = ('本机服务要求授权，请在预测器内检查激活状态。' if status == 403
                                else '本机服务不可用，本次等待。')
            self.retry_after = monotonic() + 4.0
            return _wait(advice, self.unavailable)
        decision = result.get('decision')
        if (monotonic() - now > 0.9 or result.get('ok') is not True
                or result.get('busy') or not isinstance(decision, dict) or decision.get('ready') is not True
                or result.get('unlicensed') or result.get('prediction_status') == 'observation_blocked'
                or decision.get('committed') is not True or not decision.get('decision_id')
                or decision.get('stale') or decision.get('computing')
                or decision.get('phase') != 'FINAL_BID' or decision.get('arena') != arena
                or type(decision.get('round_num')) is not int or decision['round_num'] != round_no):
            return _wait(advice, '建议尚未就绪或已过期。')
        external = decision.get('final_bid')
        if not isinstance(external, dict) or external.get('action') != 'bid':
            return _wait(advice, '外置建议停手或保持当前报价。')
        timing = external.get('timing')
        if not isinstance(timing, dict) or timing.get('mode') not in ('now', 'quick', 'snipe'):
            return _wait(advice, '等待出价时机。')
        fire = timing.get('fire_at_s_left')
        if (timing['mode'] == 'snipe' or fire is not None) and (
                type(fire) not in (int, float) or not isfinite(fire) or not 0 < seconds <= fire):
            return _wait(advice, '尚未到预测器指定的出价时机。')
        slots = external.get('remaining_bid_slots')
        caps = [advice.get('max_amount'), external.get('target_bid'), final_bid_ceiling(external)]
        amount = advice.get('amount')
        if (type(slots) is not int or slots != remaining or type(amount) is not int or amount <= 0
                or any(type(n) is not int or n <= 0 for n in caps)):
            return _wait(advice, '次数、价格或放弃线未能对齐。')
        cap = min(caps)
        if amount > cap:
            return _wait(advice, f'本地报价 {amount:,} 超过共同限价 {cap:,}。')
        return dict(advice, max_amount=cap,
                    reason=f'{advice["reason"]}；本机预测器复核限价 {cap:,}。')
