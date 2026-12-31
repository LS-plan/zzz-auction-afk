"""v1.0.13 单元测试：
1. 快捷手册原生导航 / F2 防误点「丽都城募」+ ESC 恢复；
2. 终局 <= 6s 高速轮询（<= 0.25s）、缩短 committed=False 等待上限、点击前毫秒级倒计时/离场二次复核与实测 exec_latency_ms；
3. clue_buy action="wait" / refreshing / provisional / provisional_stale_posterior 禁止抢跑点「继续」；
4. 50% 回合超时监测、高亮告警日志、安全本地兜底与 bridge_timeout_alert 上报/清零；
5. 大厅前后真实余额差校准收益战报（含 /api/telemetry/summary 权威校验）与结算 2.0s 满盘留帧（含预测器锁帧提前放行）。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.predictor_bridge import PredictorBridgeClient  # noqa: E402
from auction_afk.state_parser import (  # noqa: E402
    FINAL_BID_FAST_POLL_INTERVAL_SEC,
    PHASE_DURATION_DEFAULTS,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    SettlementSnapshot,
    detect_phase_and_round,
    is_provisional_or_wait_decision,
    parse_settlement_snapshot,
    plan_next_instruction,
)
from tests.test_v1012_profit_notify_and_robustness import (  # noqa: E402
    _install_od_stubs,
    _make_config,
)

# ---------------------------------------------------------------------------
# 1. 快捷手册防误点丽都城募 + ESC 退出重试
# ---------------------------------------------------------------------------


def test_v1013_lidu_city_fund_detection_and_native_goto_recovery(monkeypatch) -> None:
    assert detect_phase_and_round(["丽都城募", "城募等级", "典藏计划"]) == ("LIDU_CITY_FUND", 0)
    assert detect_phase_and_round(["快捷手册", "作战", "周期征讨", "迷宫诡域"]) == ("QUICK_MANUAL", 0)

    records: dict[str, list[str]] = {"info": [], "warning": [], "error": []}
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch, log_records=records)
    import auction_afk.app as app_mod

    tapped_keys: list[str] = []
    monkeypatch.setattr(
        app_mod,
        "smart_tap_key",
        lambda _ctx, key, **_kw: tapped_keys.append(str(key)) or True,
    )

    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig))
    app.last_screenshot = np.full((1080, 1920, 3), 60, dtype=np.uint8)
    app.check_and_update_current_screen = lambda: "大世界-普通"

    # Case A: 首次在大世界时优先调用 OneDragon 原生 round_by_goto_screen("快捷手册-作战")，绝不盲点固定区域
    goto_calls: list[str] = []
    app.round_by_goto_screen = lambda screen=None, screen_name=None, **_kw: (
        goto_calls.append(str(screen_name)) or SimpleNamespace(is_success=True, is_wait=False)
    )
    app.round_by_click_area = lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("不应盲点固定区域 大世界/快捷手册")
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="UNKNOWN", round_num=0)

    r_goto = app.enter_auction_lobby()
    assert r_goto.kind == "wait"
    assert goto_calls == ["快捷手册-作战"]
    assert tapped_keys == []

    # Case B: 若误入「丽都城募」，立即按 ESC 关闭并记录误点计数
    app._last_ocr_map = {"丽都城募": None, "城募等级": None}
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="LIDU_CITY_FUND", round_num=0)
    r_esc = app.enter_auction_lobby()
    assert r_esc.kind == "wait"
    assert "丽都城募" in r_esc.status
    assert tapped_keys == ["esc"]
    assert app._lidu_misclick_count == 1
    assert any("丽都城募" in w for w in records["warning"])

    # Case C: 退出丽都城募回到大世界后，直接改用 F2 打开快捷手册（避免再次误点）
    app._last_ocr_map = {}
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="UNKNOWN", round_num=0)
    r_f2 = app.enter_auction_lobby()
    assert r_f2.kind == "wait"
    assert tapped_keys == ["esc", "f2"]
    assert len(goto_calls) == 1  # 未再次调用原生点击导航


# ---------------------------------------------------------------------------
# 2. 终局 <= 6s 高速轮询 + 点击前倒计时/离场二次复核 + 实测 exec_latency_ms
# ---------------------------------------------------------------------------


def test_v1013_final_bid_fast_poll_and_shortened_uncommitted_cap() -> None:
    # 1) countdown_sec <= 6 时 timing hold / committed=False / hold 轮询间隔均 <= 0.25s
    obs_snipe_wait = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=5,
        final_bid=FinalBidSnapshot(300_000, 0, False, 5),
        predictor_decision={
            "ready": True,
            "committed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "recommended_cap": 1_500_000,
                "walk_away_bid": 1_500_000,
                "remaining_bid_slots": 5,
                "timing": {"mode": "snipe", "fire_at_s_left": 3.5},
            },
        },
    )
    inst_wait = plan_next_instruction(
        obs=obs_snipe_wait,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_wait.command == CommandType.WAIT
    assert inst_wait.wait_seconds <= FINAL_BID_FAST_POLL_INTERVAL_SEC

    # 2) countdown_sec == 5 且 committed=False 时等待间隔 <= 0.25s；countdown_sec <= 3 时不再无限卡在 committed=False
    obs_uncommitted_5s = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=5,
        final_bid=FinalBidSnapshot(300_000, 0, False, 5),
        predictor_decision={
            "ready": True,
            "committed": False,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "recommended_cap": 1_500_000,
                "walk_away_bid": 1_500_000,
                "remaining_bid_slots": 5,
            },
        },
    )
    inst_u5 = plan_next_instruction(
        obs=obs_uncommitted_5s,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_u5.command == CommandType.WAIT
    assert inst_u5.wait_seconds <= FINAL_BID_FAST_POLL_INTERVAL_SEC

    # v1.1.1：彻底移除 countdown_sec <= 3 绕过，committed=False 在任意倒计时下均必须严格 WAIT
    obs_uncommitted_3s = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        final_bid=FinalBidSnapshot(300_000, 0, False, 5),
        predictor_decision=obs_uncommitted_5s.predictor_decision,
    )
    inst_u3 = plan_next_instruction(
        obs=obs_uncommitted_3s,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_u3.command == CommandType.WAIT
    assert inst_u3.wait_seconds <= FINAL_BID_FAST_POLL_INTERVAL_SEC

    # 3) countdown_sec == 0 严禁提交出价
    obs_zero = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=0,
        final_bid=FinalBidSnapshot(300_000, 0, False, 5),
        predictor_decision=obs_snipe_wait.predictor_decision,
    )
    inst_zero = plan_next_instruction(
        obs=obs_zero,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_zero.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert inst_zero.wait_seconds <= FINAL_BID_FAST_POLL_INTERVAL_SEC


def test_v1013_final_bid_pre_click_countdown_and_screen_recheck_aborts(monkeypatch) -> None:
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig, strategy="predictor_smart_play"))
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)

    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    obs_bid = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        final_bid=FinalBidSnapshot(300_000, 0, False, 5),
        predictor_decision={
            "ready": True,
            "committed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "recommended_cap": 1_800_000,
                "walk_away_bid": 1_800_000,
                "remaining_bid_slots": 5,
            },
        },
    )
    app._observe_frame = lambda request_decision=False: obs_bid

    # Case A: 点击前二次复核读到倒计时归零 "0" -> 立即中止点击
    app._ocr_single_line = lambda _rect: "0"
    app._ocr_roi = lambda _rect=None: (["最低出价", "确认出价"], {})
    r_abort_zero = app.final_bid_decision()
    assert r_abort_zero.kind == "wait"
    assert r_abort_zero.wait <= FINAL_BID_FAST_POLL_INTERVAL_SEC
    assert "归零" in r_abort_zero.status
    assert clicks == []

    # Case B: 点击前二次复核发现画面已切到结算页（"满载而归" / "下一步"）-> 立即中止点击
    app._decision_gate.reset()
    app._ocr_single_line = lambda _rect: ""
    app._ocr_roi = lambda _rect=None: (["满载而归", "盲盒价值", "下一步"], {})
    r_abort_left = app.final_bid_decision()
    assert r_abort_left.kind == "wait"
    assert "离开终局" in r_abort_left.status
    assert clicks == []

    # Case C: 二次复核仍为有效倒计时 "2"、最高价未变且草稿金额 == 550,000 <= 1,800,000 -> 正常执行点击
    from auction_afk.const import (
        ROI_COUNTDOWN_1080,
        ROI_FINAL_TOP1_BID_1080,
        ROI_MY_PENDING_BID_1080,
    )

    app._decision_gate.reset()

    def _single_line_ok(rect):
        if rect == ROI_COUNTDOWN_1080:
            return "2"
        if rect == ROI_FINAL_TOP1_BID_1080:
            return "300,000"
        if rect == ROI_MY_PENDING_BID_1080:
            return "550,000"
        return ""

    app._ocr_single_line = _single_line_ok
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价"], {})
    r_ok = app.final_bid_decision()
    assert r_ok.kind == "wait"
    assert r_ok.status == "已提交出价"
    assert clicks == [("最低出价",), ("确认出价",)]


def test_v1013_bridge_measures_exec_latency_ms_and_injects_into_request(monkeypatch) -> None:
    client = PredictorBridgeClient("http://127.0.0.1:28765")
    client._record_rtt_ms(140.0)
    client._record_rtt_ms(180.0)
    client._record_rtt_ms(220.0)
    client.record_action_overhead_ms(320.0)
    client.record_action_overhead_ms(360.0)
    client.record_action_overhead_ms(400.0)

    est = client.estimate_exec_latency_ms()
    assert 450 <= est <= 650  # median RTT (~180) + median overhead (~360) = ~540ms

    captured_body: dict[str, Any] = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"ok": True, "decision": {"ready": True, "phase": "FINAL_BID", "round_num": 4}}).encode(
                "utf-8"
            )

    def _fake_urlopen(req, timeout=1.8):
        captured_body.update(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    dec = client.request_decision({"phase": "FINAL_BID", "round_num": 4})
    assert dec is not None and dec["ready"] is True
    assert captured_body["exec_latency_ms"] == est


# ---------------------------------------------------------------------------
# 3. 暂态 / action="wait" 禁止抢跑点「继续」
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision",
    [
        {"ready": True, "committed": True, "clue_buy": {"action": "wait", "reason": "计算中"}},
        {"ready": True, "committed": True, "refreshing": True, "clue_buy": {"action": "skip"}},
        {"ready": True, "committed": True, "provisional": True, "clue_buy": {"action": "skip"}},
        {
            "ready": True,
            "committed": True,
            "provisional_stale_posterior": True,
            "clue_buy": {"action": "skip"},
        },
        {
            "ready": True,
            "committed": True,
            "clue_buy": {"action": "skip", "provisional": True},
        },
    ],
)
def test_v1013_provisional_or_wait_never_clicks_continue_prematurely(
    monkeypatch, decision: dict[str, Any]
) -> None:
    is_prov, _ = is_provisional_or_wait_decision(decision, "CLUE_BUY")
    assert is_prov is True

    # 1) 倒计时充足 (12s > 2.5s): state_parser 必须返回 WAIT(0.35s)，绝不返回 SKIP_CLUE_STAGE
    obs = FrameObservation(
        phase="CLUE_BUY",
        round_num=1,
        countdown_sec=12,
        continue_btn_enabled=True,
        predictor_decision=decision,
    )
    inst = plan_next_instruction(
        obs=obs,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst.command == CommandType.WAIT
    assert inst.wait_seconds == pytest.approx(0.35)

    # 2) app.clue_buy_decision 同样 0.35s 短重试且绝不点「继续」
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(
        ctx,
        _make_config(AuctionAfkConfig, enable_predictor_bridge=True, strategy="predictor_smart_play"),
    )
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    clicks: list[Any] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(kws) or True
    app._observe_frame = lambda request_decision=False: obs

    res = app.clue_buy_decision()
    assert res.kind == "wait"
    assert res.wait == pytest.approx(0.35)
    assert clicks == []

    # 3) 仅当倒计时 <= 2.5s 时允许降级点「继续」防卡死
    obs_urgent = FrameObservation(
        phase="CLUE_BUY",
        round_num=1,
        countdown_sec=2,
        continue_btn_enabled=True,
        predictor_decision=decision,
    )
    inst_urgent = plan_next_instruction(
        obs=obs_urgent,
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_urgent.command == CommandType.SKIP_CLUE_STAGE


# ---------------------------------------------------------------------------
# 4. 50% 回合超时告警 + 本地安全兜底 + bridge_timeout_alert 上报与清零
# ---------------------------------------------------------------------------


def test_v1013_round_50pct_timeout_alert_fallback_and_clear(monkeypatch) -> None:
    assert PHASE_DURATION_DEFAULTS == {"CLUE_BUY": 30.0, "CLUE_AUCTION": 20.0, "FINAL_BID": 15.0}

    records: dict[str, list[str]] = {"info": [], "warning": [], "error": []}
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch, log_records=records)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(
        ctx,
        _make_config(AuctionAfkConfig, enable_predictor_bridge=True, strategy="predictor_smart_play"),
    )
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)

    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    # 初始进入第 2 轮 CLUE_BUY（初始倒计时 28s），预测器仅返回 provisional wait -> 不应超时也不点继续
    prov_dec = {"ready": True, "committed": True, "clue_buy": {"action": "wait", "provisional": True}}
    obs_start = FrameObservation(
        phase="CLUE_BUY",
        round_num=2,
        countdown_sec=28,
        continue_btn_enabled=True,
        predictor_decision=prov_dec,
    )
    app._observe_frame = lambda request_decision=False: obs_start
    r1 = app.clue_buy_decision()
    assert r1.kind == "wait"
    assert r1.wait == pytest.approx(0.35)
    assert app._active_bridge_timeout_alert is None
    assert clicks == []

    # 剩余倒计时跌至 14s（<= 50% 初始倒计时 28s）仍未拿到稳定决策 -> 触发 50% 超时告警 + 切换本地兜底直接点「继续」
    obs_half = FrameObservation(
        phase="CLUE_BUY",
        round_num=2,
        countdown_sec=14,
        continue_btn_enabled=True,
        predictor_decision=prov_dec,
    )
    app._observe_frame = lambda request_decision=False: obs_half
    r2 = app.clue_buy_decision()
    assert r2.kind == "wait"
    assert clicks == [("继续",)]

    alert = app._active_bridge_timeout_alert
    assert isinstance(alert, dict)
    assert alert["active"] is True
    assert alert["phase"] == "CLUE_BUY"
    assert alert["round_num"] == 2
    assert "[拍卖挂机][超时告警] 第2轮 CLUE_BUY 已过半（剩 14s）仍未拿到预测器稳定决策，已切换本地兜底策略" in alert["message"]
    assert any("[拍卖挂机][超时告警]" in w and "第2轮 CLUE_BUY" in w for w in records["warning"])

    # 拿到稳定决策后自动清零告警
    stable_dec = {"ready": True, "committed": True, "clue_buy": {"action": "skip"}}
    triggered = app._update_phase_timeout_tracker("CLUE_BUY", 2, 12, stable_dec)
    assert triggered is False
    assert app._active_bridge_timeout_alert is None

    # FINAL_BID 超过 50%（> 7.5s）后告警置位，并切入本地 ref_min 兜底出价；切到新回合自动清零
    app._update_phase_timeout_tracker("FINAL_BID", 4, 14, None)
    app._phase_started_ts -= 8.0  # 模拟已过 8s > 15s * 50%
    triggered_fb = app._update_phase_timeout_tracker("FINAL_BID", 4, 7, None)
    assert triggered_fb is True
    assert app._active_bridge_timeout_alert is not None
    assert app._active_bridge_timeout_alert["phase"] == "FINAL_BID"

    # 新一局新回合清零
    app._match_seq += 1
    app._update_phase_timeout_tracker("CLUE_BUY", 1, 29, None)
    assert app._active_bridge_timeout_alert is None


# ---------------------------------------------------------------------------
# 5. 大厅真实余额差校准战报 + 结算 2.0s 满盘留帧（含预测器锁帧提前放行）
# ---------------------------------------------------------------------------


def test_v1013_lobby_balance_delta_reconciles_bogus_settlement_ocr_and_summary(monkeypatch) -> None:
    # 非获拍者误读获拍者亏损 -438万 -> parse_settlement_snapshot 自动拦截归零
    st_bogus = parse_settlement_snapshot(
        ["失之交臂", "盲盒价值 2,000,000", "获拍者花费 6,380,000", "-4,380,000"]
    )
    assert st_bogus.won is False
    assert st_bogus.net_delta == 0

    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        ocr=SimpleNamespace(run_ocr=lambda _img: {}),
    )
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig, enable_predictor_bridge=False))
    app._settlement_dwell_sec = 0.0
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    app._click_ocr_or_area = lambda *a, **k: True

    # 1) 开局前大厅余额 4.45M
    ctx.ocr.run_ocr = lambda _img: {"新贵场": None, "入场费": None, "推荐本金": None, "匹配": None, "4.45M / 50K": None}
    app._observe_frame()
    assert app._match_lobby_balance_before == 4_450_000

    # 2) 结算页动画期 OCR 误报 -438万
    st_anim_bad = SettlementSnapshot(
        won=False,
        dividend_triggered=True,
        actual_value=1_200_000,
        winner_cost=5_580_000,
        net_delta=-4_380_000,
    )
    real_observe = app._observe_frame
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="SETTLEMENT", round_num=4, settlement=st_anim_bad
    )
    app.settlement_and_return()
    assert app.completed_matches == 1
    assert app.session_net_delta == -4_380_000

    # 3) 回到大厅读到真实余额 5.479M (+102.9万) -> 战报自动校准为 +1,029,000，消除 -438万 假亏损
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"新贵场": None, "入场费": None, "推荐本金": None, "匹配": None, "5,479,000 / 50K": None}
    app._observe_frame()
    assert app.session_net_delta == 1_029_000
    assert app.session_best_delta == 1_029_000
    assert app.session_worst_delta == 1_029_000
    report = app._format_profit_report()
    assert "+102.9万" in report
    assert "-438" not in report

    # 4) 在线桥接时仅采信严格匹配 (plugin_session_id, plugin_match_seq > 0) 的 /api/telemetry/summary，拒绝无身份旧局串账
    app.config.enable_predictor_bridge = True
    app._bridge.is_online = True
    app._bridge.last_settlement_info = None
    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: {"last_my_profit": 285_000}
    assert app._resolve_authoritative_settlement_profit(st_anim_bad) == st_anim_bad.net_delta

    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: {
        "last_my_profit": 285_000,
        "last_match": {
            "plugin_session_id": app._plugin_session_id,
            "plugin_match_seq": app._match_seq,
            "my_profit": 285_000,
        },
    }
    assert app._resolve_authoritative_settlement_profit(st_anim_bad) == 285_000


def test_v1013_settlement_2s_full_board_dwell_and_predictor_lock_early_release(monkeypatch) -> None:
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig, enable_predictor_bridge=True))
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)

    pushed: list[dict[str, Any]] = []
    app._bridge.push_async = lambda payload, screen_rgb=None, force=False: pushed.append(dict(payload))
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    st = SettlementSnapshot(
        won=True, dividend_triggered=False, actual_value=2_600_000, winner_cost=2_100_000, net_delta=500_000
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="SETTLEMENT", round_num=4, settlement=st
    )

    # 1) 刚进入结算页（0s < 2.0s）：必须停留留帧，不点「下一步」，同时推送结算帧给预测器
    r_wait1 = app.settlement_and_return()
    assert r_wait1.kind == "wait"
    assert "展开满帧" in r_wait1.status
    assert clicks == []
    assert app.completed_matches == 0
    assert len(pushed) == 1
    assert pushed[0]["phase"] == "SETTLEMENT"

    # 2) 满 2.0s 且连续 3 帧稳定一致后放行记录并点击「下一步」
    app._settlement_entered_ts = time.monotonic() - 2.1
    r_wait2 = app.settlement_and_return()
    assert r_wait2.kind == "wait"
    assert "滚动稳定" in r_wait2.status
    r_done = app.settlement_and_return()
    assert r_done.kind == "wait"
    assert r_done.status == "结算点击下一步"
    assert app.completed_matches == 1
    assert len(clicks) == 1 and "下一步" in clicks[0]

    # 3) 预测器提前发出满盘关键帧锁定信号（verify_state == "verified"）-> 无需苦等 2.0s 立即放行
    app._reset_match_state()
    app._bridge.is_online = True
    app._bridge.last_settlement_info = {
        "plugin_match_seq": app._match_seq,
        "verify_state": "verified",
        "my_net_profit": 420_000,
    }
    clicks.clear()
    r_early = app.settlement_and_return()
    assert r_early.status == "结算点击下一步"
    assert len(clicks) == 1
    assert app._session_match_deltas[-1] == 420_000
