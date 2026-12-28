"""v1.1.2 (P0-6) 权威救援等待态 (rescue_status="pending") 与失败关闭停手 (exhausted/fail-closed) 门控回归测试。

覆盖全部 P0-6 验收场景：
1. `rescue_status="pending"`（及 `refreshing=True` 伴随 `action="hold"` / `reason="rescue_pending"`）
   跨越 50% 半程超时窗仍持续等待轮询，严禁降级为 `None` 或回退到离线 `ref_min` / `base_cap` 出价，
   且严禁提前锁死 `_final_bid_stop_locked`；
2. 状态流转 `pending` -> `completed`（健康锚点）后，立即恢复正常出价，无残留停手锁；
3. 状态流转 `pending` -> `exhausted`（`trade_allowed=False, walk_away_bid=0`）以及非暂态
   `trade_allowed=False, refreshing=False, walk_away_bid<=0/None` 均按权威停手处理，
   跨越 50% 半程超时窗同样严禁回退到离线 `ref_min` / `base_cap`，并锁定 `_final_bid_stop_locked`；
4. 旧版预测器响应（无 `rescue_status` / `trade_allowed` 字段）与真实网络离线（`predictor_decision=None`）
   100% 保持原有兼容与降级行为。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.const import (  # noqa: E402
    ROI_COUNTDOWN_1080,
    ROI_FINAL_TOP1_BID_1080,
    ROI_MY_PENDING_BID_1080,
)
from auction_afk.state_parser import (  # noqa: E402
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    compute_dynamic_bid_cap,
    is_decision_authoritative_stop,
    is_decision_rescue_pending,
    plan_next_instruction,
)
from tests.test_v1012_profit_notify_and_robustness import (  # noqa: E402
    _install_od_stubs,
    _make_config,
)


def _make_app(monkeypatch, **cfg_overrides):
    AuctionAfkApp, AuctionAfkConfig, _, records = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        ocr=SimpleNamespace(run_ocr=lambda _img: {}, run_ocr_single_line=lambda _crop, **_kw: ""),
        screen_loader=SimpleNamespace(get_area=lambda *_a, **_kw: None),
    )
    cfg = _make_config(AuctionAfkConfig, **cfg_overrides)
    app = AuctionAfkApp(ctx, cfg)
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    app._started_logged = True
    app._plugin_session_id = "sess-p06"
    app._match_seq = 3
    app._bridge.last_match_epoch = 11
    return app, ctx, records


def _rescue_pending_decision(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contract_version": "1.1.0",
        "algo_epoch": 110,
        "ready": False,
        "committed": False,
        "refreshing": True,
        "provisional": True,
        "trade_allowed": False,
        "rescue_status": "pending",
        "trade_block_reason": "rescue_pending",
        "phase": "FINAL_BID",
        "round_num": 4,
        "match_epoch": 11,
        "plugin_session_id": "sess-p06",
        "plugin_match_seq": 3,
        "final_bid": {
            "action": "hold",
            "trade_allowed": False,
            "rescue_status": "pending",
            "recommended_button": "none",
            "walk_away_bid": None,
            "effective_walk_away_bid": None,
            "recommended_cap": None,
            "target_bid": None,
            "reason": "rescue_pending: 正在后台补充深度模拟",
        },
    }
    fb_overrides = overrides.pop("final_bid", None)
    base.update(overrides)
    if isinstance(fb_overrides, dict):
        base["final_bid"] = {**base["final_bid"], **fb_overrides}
    return base


def _rescue_completed_decision(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contract_version": "1.1.0",
        "algo_epoch": 110,
        "ready": True,
        "committed": True,
        "refreshing": False,
        "provisional": False,
        "trade_allowed": True,
        "rescue_status": "completed",
        "phase": "FINAL_BID",
        "round_num": 4,
        "match_epoch": 11,
        "plugin_session_id": "sess-p06",
        "plugin_match_seq": 3,
        "decision_id": "dec-rescued-ok",
        "final_bid": {
            "action": "bid",
            "trade_allowed": True,
            "rescue_status": "completed",
            "recommended_button": "min_bid",
            "walk_away_bid": 2_600_000,
            "effective_walk_away_bid": 2_600_000,
            "recommended_cap": 2_100_000,
            "target_bid": 1_100_000,
            "remaining_bid_slots": 5,
        },
    }
    fb_overrides = overrides.pop("final_bid", None)
    base.update(overrides)
    if isinstance(fb_overrides, dict):
        base["final_bid"] = {**base["final_bid"], **fb_overrides}
    return base


def _rescue_exhausted_decision(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contract_version": "1.1.0",
        "algo_epoch": 110,
        "ready": True,
        "committed": True,
        "refreshing": False,
        "provisional": False,
        "trade_allowed": False,
        "rescue_status": "exhausted",
        "trade_block_reason": "low_ess_wide_spread",
        "phase": "FINAL_BID",
        "round_num": 4,
        "match_epoch": 11,
        "plugin_session_id": "sess-p06",
        "plugin_match_seq": 3,
        "decision_id": "dec-rescued-exhausted",
        "final_bid": {
            "action": "stop",
            "trade_allowed": False,
            "rescue_status": "exhausted",
            "recommended_button": "none",
            "walk_away_bid": 0,
            "effective_walk_away_bid": 0,
            "recommended_cap": 0,
            "target_bid": None,
            "stop_reason": "深度救援后 ESS 仍不足，严格停手",
        },
    }
    fb_overrides = overrides.pop("final_bid", None)
    base.update(overrides)
    if isinstance(fb_overrides, dict):
        base["final_bid"] = {**base["final_bid"], **fb_overrides}
    return base


# ---------------------------------------------------------------------------
# 1. rescue_status="pending" 跨越半程超时窗不降级、不出价、不锁死停手
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pending_dec",
    [
        _rescue_pending_decision(),
        # 即使不含 rescue_status 字段，只要 refreshing=True 且 action="hold" 或 reason="rescue_pending" 同样识别为 pending
        {
            "contract_version": "1.1.0",
            "ready": False,
            "committed": False,
            "refreshing": True,
            "trade_allowed": False,
            "phase": "FINAL_BID",
            "round_num": 4,
            "match_epoch": 11,
            "plugin_session_id": "sess-p06",
            "plugin_match_seq": 3,
            "final_bid": {"action": "hold", "walk_away_bid": None, "reason": "rescue_pending"},
        },
        {
            "contract_version": "1.1.0",
            "ready": True,
            "committed": False,
            "refreshing": True,
            "trade_allowed": False,
            "phase": "FINAL_BID",
            "round_num": 4,
            "match_epoch": 11,
            "plugin_session_id": "sess-p06",
            "plugin_match_seq": 3,
            "final_bid": {"action": "hold", "walk_away_bid": None},
        },
    ],
)
def test_p06_rescue_pending_holds_across_half_window_without_offline_fallback(
    monkeypatch, pending_dec: dict[str, Any]
) -> None:
    is_pend, _ = is_decision_rescue_pending(pending_dec)
    assert is_pend is True
    assert is_decision_authoritative_stop(pending_dec)[0] is False

    # state_parser 层：即使 ref_min=3,500,000 且 base_cap=2,000,000，也绝不回退离线保底
    cap, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=2_000_000,
        ref_min=3_500_000,
        board_stats=BoardQuickStats(red_cells=2),
        enable_ref_floor_boost=True,
        predictor_decision=pending_dec,
    )
    assert cap == 0

    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
        enable_ref_floor_boost=True,
    )
    clicks: list[Any] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(kws) or True

    fake_t = {"now": 100.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_t["now"])

    # t=100s (countdown=14s) -> t=109s (countdown=5s, 已超过 15s 阶段 50% 阈值 7.5s 且剩 <= 50% 初始倒计时)
    for dt, cd in ((0.0, 14), (4.0, 10), (8.5, 6), (10.0, 5)):
        fake_t["now"] = 100.0 + dt
        obs = FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=cd,
            ref_min=3_500_000,
            final_bid=FinalBidSnapshot(600_000, 0, False, 5),
            predictor_decision=pending_dec,
        )
        app._observe_frame = lambda request_decision=False, _obs=obs: _obs
        res = app.final_bid_decision()
        assert res.kind == "wait"
        assert "救援" in res.status
        assert app._phase_timeout_triggered is False
        assert app._active_bridge_timeout_alert is None
        assert app._final_bid_stop_locked is False
        assert clicks == []
        assert app.match_final_bids == 0


# ---------------------------------------------------------------------------
# 2. pending -> completed 立即恢复正常出价（无残留停手锁）
# ---------------------------------------------------------------------------


def test_p06_transition_pending_to_completed_resumes_normal_bidding(monkeypatch) -> None:
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
        enable_ref_floor_boost=True,
    )
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    fake_t = {"now": 200.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_t["now"])

    # Phase A: pending 跨越半程超时（countdown 14s -> 6s -> 5s）
    pending_dec = _rescue_pending_decision()
    for dt, cd in ((0.0, 14), (8.5, 6), (9.5, 5)):
        fake_t["now"] = 200.0 + dt
        obs_p = FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=cd,
            ref_min=3_500_000,
            final_bid=FinalBidSnapshot(600_000, 0, False, 5),
            predictor_decision=pending_dec,
        )
        app._observe_frame = lambda request_decision=False, _obs=obs_p: _obs
        res_p = app.final_bid_decision()
        assert res_p.kind == "wait"
        assert app._final_bid_stop_locked is False
        assert clicks == []

    # Phase B: 救援完成 -> completed 健康锚点到达，倒计时 3s 立即恢复正常出价
    fake_t["now"] = 211.0
    completed_dec = _rescue_completed_decision()
    obs_ok = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        ref_min=3_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=completed_dec,
    )
    app._observe_frame = lambda request_decision=False: obs_ok
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 5"], {})

    def _single_line_ok(rect):
        if rect == ROI_COUNTDOWN_1080:
            return "2"
        if rect == ROI_FINAL_TOP1_BID_1080:
            return "600,000"
        if rect == ROI_MY_PENDING_BID_1080:
            return "1,100,000"
        return ""

    app._ocr_single_line = _single_line_ok

    res_bid = app.final_bid_decision()
    assert res_bid.kind == "wait"
    assert res_bid.status == "已提交出价"
    assert app._final_bid_stop_locked is False
    assert clicks == [("最低出价",), ("确认出价",)]
    assert app.match_final_bids == 1


# ---------------------------------------------------------------------------
# 3. pending -> exhausted 与非暂态 fail-closed 权威停手禁止离线降级
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stop_dec",
    [
        _rescue_exhausted_decision(),
        # 即使 exhausted 时 ready=False / committed=False，也必须权威停手且禁止离线降级
        _rescue_exhausted_decision(ready=False, committed=False),
        # 无 rescue_status，但 trade_allowed=False 且 refreshing=False 且 walk_away_bid=0 / None
        {
            "contract_version": "1.1.0",
            "ready": False,
            "committed": False,
            "refreshing": False,
            "trade_allowed": False,
            "trade_block_reason": "low_ess",
            "phase": "FINAL_BID",
            "round_num": 4,
            "match_epoch": 11,
            "plugin_session_id": "sess-p06",
            "plugin_match_seq": 3,
            "final_bid": {
                "action": "stop",
                "trade_allowed": False,
                "walk_away_bid": 0,
                "effective_walk_away_bid": 0,
                "recommended_button": "none",
            },
        },
        {
            "contract_version": "1.1.0",
            "ready": True,
            "committed": False,
            "refreshing": False,
            "trade_allowed": False,
            "trade_block_reason": "bounds_only_fail_closed",
            "phase": "FINAL_BID",
            "round_num": 4,
            "match_epoch": 11,
            "plugin_session_id": "sess-p06",
            "plugin_match_seq": 3,
            "final_bid": {
                "action": "stop",
                "trade_allowed": False,
                "walk_away_bid": None,
                "effective_walk_away_bid": None,
                "recommended_button": "none",
            },
        },
    ],
)
def test_p06_transition_pending_to_exhausted_and_fail_closed_forbids_offline_fallback(
    monkeypatch, stop_dec: dict[str, Any]
) -> None:
    assert is_decision_rescue_pending(stop_dec)[0] is False
    assert is_decision_authoritative_stop(stop_dec)[0] is True

    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
        enable_ref_floor_boost=True,
    )
    clicks: list[Any] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(kws) or True

    fake_t = {"now": 300.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_t["now"])

    # 先经历 pending，再转入 exhausted / fail-closed，均已超过 50% 半程窗口
    obs_p = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=14,
        ref_min=3_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=_rescue_pending_decision(),
    )
    app._observe_frame = lambda request_decision=False: obs_p
    app.final_bid_decision()
    assert app._final_bid_stop_locked is False

    fake_t["now"] = 309.0
    obs_stop = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=5,
        ref_min=3_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=stop_dec,
    )
    app._observe_frame = lambda request_decision=False: obs_stop
    res_stop = app.final_bid_decision()
    assert res_stop.kind == "wait"
    assert app._phase_timeout_triggered is False
    assert app._final_bid_stop_locked is True
    assert clicks == []
    assert app.match_final_bids == 0

    # 后续即便网络瞬断返回 None，也绝不得复活离线 ref_min / base_cap 出价
    fake_t["now"] = 311.0
    obs_none = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        ref_min=3_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=None,
    )
    app._observe_frame = lambda request_decision=False: obs_none
    res_none = app.final_bid_decision()
    assert res_none.kind == "wait"
    assert clicks == []
    assert app.match_final_bids == 0


# ---------------------------------------------------------------------------
# 4. 旧版预测器响应（无 rescue_status）与真实预测器离线保持原有兼容行为
# ---------------------------------------------------------------------------


def test_p06_legacy_payload_and_genuine_offline_preserve_existing_behavior(monkeypatch) -> None:
    # 4A: 旧版预测器响应（无 rescue_status / trade_allowed / contract_version）正常按 recommended_cap 出价
    legacy_dec = {
        "ready": True,
        "committed": True,
        "final_bid": {"recommended_cap": 2_200_000},
    }
    assert is_decision_rescue_pending(legacy_dec)[0] is False
    assert is_decision_authoritative_stop(legacy_dec)[0] is False

    obs_legacy = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=4,
        ref_min=1_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=legacy_dec,
    )
    inst_legacy = plan_next_instruction(
        obs=obs_legacy,
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_legacy.command == CommandType.SUBMIT_MIN_BID
    assert inst_legacy.dynamic_bid_cap == 2_200_000

    # 4B: 真实预测器离线（predictor_decision=None）跨越 50% 超时后，依然平滑降级到 ref_min 保底
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
        enable_ref_floor_boost=True,
    )
    fake_t = {"now": 400.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_t["now"])

    assert app._update_phase_timeout_tracker("FINAL_BID", 4, 14, None) is False
    fake_t["now"] = 408.5
    assert app._update_phase_timeout_tracker("FINAL_BID", 4, 6, None) is True
    assert app._active_bridge_timeout_alert is not None
    assert app._active_bridge_timeout_alert["active"] is True

    cap_offline, note_offline = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=1_200_000,
        ref_min=3_500_000,
        board_stats=BoardQuickStats(),
        enable_ref_floor_boost=True,
        predictor_decision=None,
        prior_stop_locked=False,
    )
    assert cap_offline == 3_500_000
    assert "离线降级保底" in note_offline

    # 4C: 桥接层标记 busy/stale/cached 时附加的 trade_allowed=False 不应误判为权威 fail-closed 停手
    busy_cached_dec = {
        "contract_version": "1.1.0",
        "ready": True,
        "committed": True,
        "busy": True,
        "stale": True,
        "cached": True,
        "trade_allowed": False,
        "trade_block_reason": "server_busy_no_new_trade",
        "final_bid": {"action": "stop", "walk_away_bid": 0},
    }
    assert is_decision_rescue_pending(busy_cached_dec)[0] is False
    assert is_decision_authoritative_stop(busy_cached_dec)[0] is False
