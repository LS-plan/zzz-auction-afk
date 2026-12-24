"""v1.1.1 执行安全收口与三端契约统一回归测试。

覆盖全部 v1.1.1 交付项：
1. 统一 AFK 执行门禁（ready / committed / trade_allowed / !busy / !stale / !cached / !provisional
   / !refreshing / same_match_round_phase / action=="bid" / W>0 && effective_W>0
   / next_legal <= target <= min(W, effective_W, enabled_user_cap) / target_on_grid / draft_verified）；
2. 彻底删除全部 committed=False 绕过路径（倒计时 <= 3s 及最后 6 秒等待 >= 0.8s 均严格 WAIT，零点击）；
3. 显式 walk_away_bid==0 绝不被 effective_walk_away_bid 覆盖、新版契约 W=None 严格等待不复活、
   recommended_cap 仅作展示、旧协议兼容仅限明确识别无 contract_version/action 的历史响应；
4. provisional / refreshing / cached 在终局、线索购买、线索抢拍与提前竞拍中一律禁止新交易；
5. PredictorBridgeClient 按 match_epoch / plugin_session_id / plugin_match_seq / phase / round_num
   隔离缓存，且缓存结果强制标记 cached=True & trade_allowed=False，绝不授权新出价；
6. 健康检查校验 contract_version=="1.1.0" 与 algo_epoch==110（旧版缺失字段明确报版本不兼容），
   PREDICTOR_RELEASES_URL 指向 zzz-auction/zzz-auction-predictor；
7. 阶段窗口统一为 30 / 20 / 15 秒，倒计时未知（None）时禁止由墙钟伪造 50% 告警或触发交易降级；
8. 版本号同步升级至 1.1.1 / versionCode 18 / PLUGIN_VERSION="1.1.1"。
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const
from auction_afk.const import (
    ROI_COUNTDOWN_1080,
    ROI_FINAL_TOP1_BID_1080,
    ROI_MY_PENDING_BID_1080,
    is_legal_bid_on_grid,
)
from auction_afk.predictor_bridge import (
    MIN_COMPATIBLE_PREDICTOR_VERSION,
    PLUGIN_VERSION,
    PREDICTOR_RELEASES_URL,
    REQUIRED_ALGO_EPOCH,
    REQUIRED_BRIDGE_CONTRACT_VERSION,
    PredictorBridgeClient,
    check_predictor_compatibility,
)
from auction_afk.state_parser import (
    PHASE_DURATION_DEFAULTS,
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    compute_dynamic_bid_cap,
    is_legacy_final_bid_protocol,
    plan_next_instruction,
)
from tests.test_v1012_profit_notify_and_robustness import (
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
    return app, ctx, records


def _valid_v110_decision(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contract_version": "1.1.0",
        "algo_epoch": 110,
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "busy": False,
        "stale": False,
        "cached": False,
        "provisional": False,
        "refreshing": False,
        "phase": "FINAL_BID",
        "round_num": 4,
        "match_epoch": 7,
        "plugin_session_id": "sess-1",
        "plugin_match_seq": 2,
        "decision_id": "dec-v111-1",
        "final_bid": {
            "action": "bid",
            "recommended_button": "min_bid",
            "walk_away_bid": 2_600_000,
            "effective_walk_away_bid": 2_600_000,
            "recommended_cap": 1_600_000,
            "target_bid": 1_100_000,
            "risk_profile": "balanced",
            "remaining_bid_slots": 4,
        },
    }
    fb_overrides = overrides.pop("final_bid", None)
    base.update(overrides)
    if isinstance(fb_overrides, dict):
        base["final_bid"] = {**base["final_bid"], **fb_overrides}
    return base


def _plan_final_bid(
    decision: dict[str, Any] | None,
    *,
    arena_key: str = "tycoon",
    highest_bid: int = 600_000,
    countdown_sec: int | None = 3,
    round_num: int = 4,
    ref_min: int = 2_500_000,
    max_final_bid_cap: int = 0,
    prior_stop_locked: bool = False,
    expected_match_epoch: int | None = 7,
    expected_session_id: str | None = "sess-1",
    expected_match_seq: int | None = 2,
):
    obs = FrameObservation(
        phase="FINAL_BID",
        round_num=round_num,
        countdown_sec=countdown_sec,
        ref_min=ref_min,
        final_bid=FinalBidSnapshot(highest_bid, 0, False, 4),
        predictor_decision=decision,
    )
    return plan_next_instruction(
        obs=obs,
        strategy="predictor_smart_play",
        arena_key=arena_key,
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        max_final_bid_cap=max_final_bid_cap,
        prior_stop_locked=prior_stop_locked,
        expected_match_epoch=expected_match_epoch,
        expected_session_id=expected_session_id,
        expected_match_seq=expected_match_seq,
    )


# ---------------------------------------------------------------------------
# 1. 统一执行门禁：全条件放行 + 单条件破坏即拦截
# ---------------------------------------------------------------------------


def test_v111_unified_gate_allows_fully_valid_decision_and_blocks_single_violations() -> None:
    # 全部条件满足 -> 放行 SUBMIT_MIN_BID（且 recommended_cap=1.6M 仅作展示，不截断 W=2.6M）
    ok_dec = _valid_v110_decision(
        final_bid={
            "walk_away_bid": 2_600_000,
            "effective_walk_away_bid": 2_600_000,
            "recommended_cap": 1_100_000,
            "target_bid": 2_100_000,
        }
    )
    inst_ok = _plan_final_bid(ok_dec, highest_bid=1_600_000, countdown_sec=4)
    assert inst_ok.command == CommandType.SUBMIT_MIN_BID
    assert inst_ok.dynamic_bid_cap == 2_600_000
    assert inst_ok.target_bid == 2_100_000

    # 任一门禁条件不满足 -> 绝不返回 SUBMIT_MIN_BID
    blocked_variants: list[tuple[str, dict[str, Any], CommandType]] = [
        ("not_ready", _valid_v110_decision(ready=False), CommandType.WAIT),
        ("uncommitted_false", _valid_v110_decision(committed=False), CommandType.WAIT),
        ("uncommitted_none", _valid_v110_decision(committed=None), CommandType.WAIT),
        ("trade_disallowed", _valid_v110_decision(trade_allowed=False), CommandType.HOLD_OR_EAT_DIVIDEND),
        ("trade_allowed_none", _valid_v110_decision(trade_allowed=None), CommandType.HOLD_OR_EAT_DIVIDEND),
        ("busy", _valid_v110_decision(busy=True), CommandType.WAIT),
        ("stale", _valid_v110_decision(stale=True), CommandType.WAIT),
        ("cached", _valid_v110_decision(cached=True), CommandType.WAIT),
        ("provisional", _valid_v110_decision(provisional=True), CommandType.WAIT),
        ("refreshing", _valid_v110_decision(refreshing=True), CommandType.WAIT),
        ("fb_provisional", _valid_v110_decision(final_bid={"provisional": True}), CommandType.WAIT),
        ("fb_refreshing", _valid_v110_decision(final_bid={"refreshing": True}), CommandType.WAIT),
        ("wrong_phase", _valid_v110_decision(phase="CLUE_AUCTION"), CommandType.WAIT),
        ("wrong_round", _valid_v110_decision(round_num=3), CommandType.WAIT),
        ("wrong_match_epoch", _valid_v110_decision(match_epoch=6), CommandType.WAIT),
        ("wrong_session_id", _valid_v110_decision(plugin_session_id="sess-old"), CommandType.WAIT),
        ("wrong_match_seq", _valid_v110_decision(plugin_match_seq=1), CommandType.WAIT),
        ("action_hold", _valid_v110_decision(final_bid={"action": "hold"}), CommandType.HOLD_OR_EAT_DIVIDEND),
        ("action_stop", _valid_v110_decision(final_bid={"action": "stop"}), CommandType.HOLD_OR_EAT_DIVIDEND),
        ("missing_target_in_v110", _valid_v110_decision(final_bid={"target_bid": None}), CommandType.WAIT),
        (
            "target_above_min_w_eff_w",
            _valid_v110_decision(
                final_bid={
                    "walk_away_bid": 2_600_000,
                    "effective_walk_away_bid": 1_600_000,
                    "target_bid": 2_100_000,
                }
            ),
            CommandType.HOLD_OR_EAT_DIVIDEND,
        ),
        (
            "target_above_raw_w_when_eff_higher",
            _valid_v110_decision(
                final_bid={
                    "walk_away_bid": 1_600_000,
                    "effective_walk_away_bid": 2_600_000,
                    "target_bid": 2_100_000,
                }
            ),
            CommandType.HOLD_OR_EAT_DIVIDEND,
        ),
    ]
    for label, dec, expected_cmd in blocked_variants:
        inst = _plan_final_bid(dec, highest_bid=600_000, countdown_sec=2)
        assert inst.command == expected_cmd, f"{label}: expected {expected_cmd}, got {inst.command} ({inst.reason})"
        assert inst.command != CommandType.SUBMIT_MIN_BID


# ---------------------------------------------------------------------------
# 2. 彻底删除全部 committed=False 绕过（<=3s 与最后 6 秒等待 >=0.8s 均零出价）
# ---------------------------------------------------------------------------


def test_v111_uncommitted_never_bypasses_even_at_1s_or_after_waiting_1s_in_app(monkeypatch) -> None:
    # 1) state_parser 层：倒计时 3s / 2s / 1s 均严格 WAIT
    for cd in (5, 3, 2, 1):
        inst = _plan_final_bid(_valid_v110_decision(committed=False), countdown_sec=cd)
        assert inst.command == CommandType.WAIT
        assert inst.dynamic_bid_cap == 0

    # 2) app.final_bid_decision 层：在最后 6 秒连续等待超过 2.0 秒，绝不触发旧 0.8s 绕过，零点击
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    app._plugin_session_id = "sess-1"
    app._match_seq = 2
    app._bridge.last_match_epoch = 7
    clicks: list[Any] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(kws) or True

    fake_t = {"now": 500.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_t["now"])

    obs_uncomm = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=_valid_v110_decision(committed=False),
    )
    app._observe_frame = lambda request_decision=False: obs_uncomm
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 5"], {})
    app._ocr_single_line = lambda r: (
        "2" if r == ROI_COUNTDOWN_1080 else ("600,000" if r == ROI_FINAL_TOP1_BID_1080 else "1,100,000")
    )

    for dt in (0.0, 0.5, 1.0, 2.0):
        fake_t["now"] = 500.0 + dt
        res = app.final_bid_decision()
        assert res.kind == "wait"
        assert clicks == []
        assert app.match_final_bids == 0

    # 3) 当 committed=True 且所有门禁均通过，但草稿回读不匹配（draft_verified=False）-> 仍拒绝点击确认出价
    app._decision_gate.reset()
    obs_bad_draft = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        final_bid=FinalBidSnapshot(600_000, 1_100_000, False, 5),
        predictor_decision=_valid_v110_decision(
            committed=True,
            final_bid={"recommended_button": "confirm_bid", "target_bid": 1_100_000},
        ),
    )
    app._observe_frame = lambda request_decision=False: obs_bad_draft
    app._ocr_single_line = lambda r: (
        "2"
        if r == ROI_COUNTDOWN_1080
        else ("600,000" if r == ROI_FINAL_TOP1_BID_1080 else ("1,600,000" if r == ROI_MY_PENDING_BID_1080 else ""))
    )
    res_bad_draft = app.final_bid_decision()
    assert res_bad_draft.kind == "wait"
    assert clicks == []
    assert app.match_final_bids == 0


# ---------------------------------------------------------------------------
# 3. 显式 W=0 不可被 effective_W 覆盖 & 新版契约 W=None 严格等待绝不复活
# ---------------------------------------------------------------------------


def test_v111_explicit_zero_w_never_overridden_and_none_w_never_revives(monkeypatch) -> None:
    board = BoardQuickStats(red_cells=3)

    # Case A: walk_away_bid == 0 且 effective_walk_away_bid == 2,600,000 -> 必须严格停手(0)！
    dec_w_zero_eff_pos = _valid_v110_decision(
        final_bid={
            "action": "bid",
            "walk_away_bid": 0,
            "effective_walk_away_bid": 2_600_000,
            "recommended_cap": 2_600_000,
            "target_bid": 1_100_000,
        }
    )
    cap_a, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        ref_min=2_500_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision=dec_w_zero_eff_pos,
    )
    assert cap_a == 0
    inst_a = _plan_final_bid(dec_w_zero_eff_pos)
    assert inst_a.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert inst_a.dynamic_bid_cap == 0

    # app._update_final_bid_stop_lock 与 _build_bid_intent 同样必须锁定停手、max_allowed_bid==0
    app, _ctx, _ = _make_app(monkeypatch, strategy="predictor_smart_play", arena="tycoon")
    app._plugin_session_id = "sess-1"
    app._match_seq = 2
    app._bridge.last_match_epoch = 7
    obs_a = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=4,
        ref_min=2_500_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=dec_w_zero_eff_pos,
    )
    app._update_final_bid_stop_lock(obs_a)
    assert app._final_bid_stop_locked is True
    intent_a = app._build_bid_intent(
        obs_a,
        SimpleNamespace(dynamic_bid_cap=2_600_000, target_bid=1_100_000, recommended_button="min_bid"),  # type: ignore[arg-type]
    )
    assert intent_a.max_allowed_bid == 0

    # Case B: 新版契约下 W=None 或 effective_W=None（即便 target_bid/recommended_cap/ref_min 均正）-> 严格 WAIT，绝不回退！
    for fb_patch in (
        {"walk_away_bid": None, "effective_walk_away_bid": None, "target_bid": 1_100_000, "recommended_cap": 2_600_000},
        {"walk_away_bid": None, "effective_walk_away_bid": 2_600_000, "target_bid": 1_100_000, "recommended_cap": 2_600_000},
        {"walk_away_bid": 2_600_000, "effective_walk_away_bid": None, "target_bid": 1_100_000, "recommended_cap": 2_600_000},
    ):
        dec_none = _valid_v110_decision(final_bid=fb_patch)
        cap_n, _ = compute_dynamic_bid_cap(
            strategy="predictor_smart_play",
            arena_key="tycoon",
            base_cap=0,
            ref_min=2_500_000,
            board_stats=board,
            enable_ref_floor_boost=True,
            predictor_decision=dec_none,
        )
        assert cap_n == 0
        inst_n = _plan_final_bid(dec_none, prior_stop_locked=False)
        assert inst_n.command == CommandType.WAIT
        assert inst_n.dynamic_bid_cap == 0

        obs_n = FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=4,
            ref_min=2_500_000,
            final_bid=FinalBidSnapshot(600_000, 0, False, 5),
            predictor_decision=dec_none,
        )
        intent_n = app._build_bid_intent(
            obs_n,
            SimpleNamespace(dynamic_bid_cap=2_600_000, target_bid=1_100_000, recommended_button="min_bid"),  # type: ignore[arg-type]
        )
        assert intent_n.max_allowed_bid == 0

    # Case C: 旧协议兼容分支仅限无 contract_version、无 action、无 W/target 的历史旧响应
    legacy_ok = {"ready": True, "committed": True, "final_bid": {"recommended_cap": 2_000_000}}
    assert is_legacy_final_bid_protocol(legacy_ok) is True
    not_legacy_with_action = {
        "ready": True,
        "committed": True,
        "final_bid": {"action": "bid", "recommended_cap": 2_000_000},
    }
    assert is_legacy_final_bid_protocol(not_legacy_with_action) is False
    inst_not_legacy = _plan_final_bid(
        not_legacy_with_action,
        arena_key="upstart",
        highest_bid=250_000,
        expected_match_epoch=None,
        expected_session_id=None,
        expected_match_seq=None,
    )
    assert inst_not_legacy.command == CommandType.WAIT


# ---------------------------------------------------------------------------
# 4. 三场次权威网格校验（target_on_grid）+ 线索阶段 provisional/refreshing/cached 禁交易
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arena_key,highest,legal_target,off_grid_target",
    [
        ("public", 0, 30_000, 40_000),
        ("public", 30_000, 70_000, 60_000),
        ("upstart", 0, 250_000, 350_000),
        ("upstart", 250_000, 750_000, 600_000),
        ("tycoon", 0, 600_000, 700_000),
        ("tycoon", 600_000, 1_600_000, 1_300_000),
    ],
)
def test_v111_target_on_grid_enforced_across_all_three_venues(
    arena_key: str,
    highest: int,
    legal_target: int,
    off_grid_target: int,
) -> None:
    assert is_legal_bid_on_grid(legal_target, arena_key, current_highest_bid=highest) is True
    assert is_legal_bid_on_grid(off_grid_target, arena_key, current_highest_bid=highest) is False

    w_cap = max(legal_target, off_grid_target) + 1_000_000
    dec_ok = _valid_v110_decision(
        final_bid={
            "walk_away_bid": w_cap,
            "effective_walk_away_bid": w_cap,
            "target_bid": legal_target,
        }
    )
    inst_ok = _plan_final_bid(dec_ok, arena_key=arena_key, highest_bid=highest)
    assert inst_ok.command == CommandType.SUBMIT_MIN_BID
    assert inst_ok.target_bid == legal_target

    dec_bad = _valid_v110_decision(
        final_bid={
            "walk_away_bid": w_cap,
            "effective_walk_away_bid": w_cap,
            "target_bid": off_grid_target,
        }
    )
    inst_bad = _plan_final_bid(dec_bad, arena_key=arena_key, highest_bid=highest)
    assert inst_bad.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert "合法出价网格" in inst_bad.reason


def test_v111_provisional_refreshing_cached_uncommitted_blocked_in_clue_phases() -> None:
    # CLUE_AUCTION: provisional / refreshing / cached / uncommitted 均不得竞价
    for flag_patch in (
        {"provisional": True},
        {"refreshing": True},
        {"cached": True},
        {"committed": False},
        {"match_epoch": 99},
    ):
        dec_auc = {
            "contract_version": "1.1.0",
            "algo_epoch": 110,
            "ready": True,
            "committed": True,
            "trade_allowed": True,
            "phase": "CLUE_AUCTION",
            "round_num": 2,
            "match_epoch": 7,
            "clue_auction": {"action": "bid_slot", "slot": 1, "reason": "test"},
            **flag_patch,
        }
        inst = plan_next_instruction(
            obs=FrameObservation(phase="CLUE_AUCTION", round_num=2, countdown_sec=3, predictor_decision=dec_auc),
            strategy="predictor_smart_play",
            arena_key="upstart",
            base_cap=0,
            preferred_agent="yeshunguang",
            enable_asset_guard=True,
            enable_ref_floor_boost=True,
            match_wait_seconds=5.0,
            expected_match_epoch=7,
        )
        assert inst.command == CommandType.WAIT

    # CLUE_BUY: committed=False 即使倒计时 <= 2s 也绝不得 BUY_CLUE_SLOT（仅可继续/跳过或等待）
    dec_buy_uncomm = {
        "contract_version": "1.1.0",
        "algo_epoch": 110,
        "ready": True,
        "committed": False,
        "trade_allowed": True,
        "phase": "CLUE_BUY",
        "round_num": 1,
        "clue_buy": {"action": "buy_slot", "slot": 1, "reason": "uncommitted buy"},
    }
    inst_buy_2s = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=1,
            countdown_sec=2,
            continue_btn_enabled=True,
            predictor_decision=dec_buy_uncomm,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_buy_2s.command != CommandType.BUY_CLUE_SLOT


# ---------------------------------------------------------------------------
# 5. 桥接缓存按 match_epoch / 会话 / 局序隔离 & cached=True 仅展示禁出价
# ---------------------------------------------------------------------------


def test_v111_bridge_cache_isolated_by_match_epoch_session_seq_and_never_authorizes_bid(
    monkeypatch,
) -> None:
    fake_clock = {"t": 200.0}
    monkeypatch.setattr("auction_afk.predictor_bridge.time.monotonic", lambda: fake_clock["t"])

    cli = PredictorBridgeClient("http://127.0.0.1:28797")
    cli.apply_server_feedback(
        {
            "ok": True,
            "busy": False,
            "match_epoch": 10,
            "decision": {
                "contract_version": "1.1.0",
                "algo_epoch": 110,
                "ready": True,
                "committed": True,
                "trade_allowed": True,
                "phase": "FINAL_BID",
                "round_num": 4,
                "match_epoch": 10,
                "decision_id": "ep10-d1",
                "final_bid": {
                    "action": "bid",
                    "walk_away_bid": 2_600_000,
                    "effective_walk_away_bid": 2_600_000,
                    "target_bid": 1_100_000,
                },
            },
        },
        request_scope=("sess-A", 3, 10),
    )

    fake_clock["t"] = 201.0

    # 1) 同会话、同局序、同 match_epoch、同阶段、同回合 -> 返回只读 cached=True & trade_allowed=False
    reused = cli._get_reusable_cached_decision(
        "FINAL_BID",
        4,
        max_age_sec=3.0,
        match_epoch=10,
        plugin_session_id="sess-A",
        plugin_match_seq=3,
    )
    assert reused is not None
    assert reused["cached"] is True
    assert reused["busy"] is True
    assert reused["stale"] is True
    assert reused["trade_allowed"] is False

    # cached=True 送入策略引擎绝不授权新出价
    inst_cached = _plan_final_bid(
        reused,
        expected_match_epoch=10,
        expected_session_id="sess-A",
        expected_match_seq=3,
    )
    assert inst_cached.command == CommandType.WAIT

    # 2) 跨 match_epoch / 跨 plugin_match_seq / 跨 plugin_session_id / 跨回合 / 跨阶段 -> 严格返回 None
    assert (
        cli._get_reusable_cached_decision(
            "FINAL_BID", 4, match_epoch=11, plugin_session_id="sess-A", plugin_match_seq=3
        )
        is None
    )
    assert (
        cli._get_reusable_cached_decision(
            "FINAL_BID", 4, match_epoch=10, plugin_session_id="sess-A", plugin_match_seq=4
        )
        is None
    )
    assert (
        cli._get_reusable_cached_decision(
            "FINAL_BID", 4, match_epoch=10, plugin_session_id="sess-B", plugin_match_seq=3
        )
        is None
    )
    assert (
        cli._get_reusable_cached_decision(
            "FINAL_BID", 3, match_epoch=10, plugin_session_id="sess-A", plugin_match_seq=3
        )
        is None
    )
    assert (
        cli._get_reusable_cached_decision(
            "CLUE_AUCTION", 4, match_epoch=10, plugin_session_id="sess-A", plugin_match_seq=3
        )
        is None
    )

    # 3) 超时请求切入新一局（plugin_match_seq=4）时，清空旧缓存，绝不泄漏上一局缓存
    monkeypatch.setattr(
        "auction_afk.predictor_bridge.urllib.request.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    res_new_match = cli.request_decision(
        {
            "phase": "FINAL_BID",
            "round_num": 4,
            "plugin_session_id": "sess-A",
            "plugin_match_seq": 4,
        }
    )
    assert res_new_match is None
    assert cli.last_decision is None


# ---------------------------------------------------------------------------
# 6. 健康检查 contract_version=="1.1.0" & algo_epoch==110 + Releases URL
# ---------------------------------------------------------------------------


def test_v111_health_check_contract_version_algo_epoch_and_releases_url() -> None:
    assert PREDICTOR_RELEASES_URL == "https://github.com/zzz-auction/zzz-auction-predictor/releases"
    assert PLUGIN_VERSION == "1.1.1"
    assert MIN_COMPATIBLE_PREDICTOR_VERSION == "1.1.0"
    assert REQUIRED_BRIDGE_CONTRACT_VERSION == "1.1.0"
    assert REQUIRED_ALGO_EPOCH == 110

    ok_v111, reason_ok = check_predictor_compatibility(
        {
            "ok": True,
            "version": "1.1.1",
            "contract_version": "1.1.0",
            "algo_epoch": 110,
            "min_plugin_version": "1.1.0",
            "bridge_compatible": True,
        }
    )
    assert ok_v111 is True and reason_ok == ""

    # 老版本缺失 contract_version 或 algo_epoch -> 明确报版本不兼容
    bad_cases = [
        ({"ok": True, "version": "1.0.16"}, "1.1.0"),
        ({"ok": True, "version": "1.1.0"}, "contract_version"),
        ({"ok": True, "version": "1.1.0", "contract_version": "1.1.0"}, "algo_epoch"),
        ({"ok": True, "version": "1.1.0", "contract_version": "1.0.0", "algo_epoch": 110}, "1.1.0"),
        ({"ok": True, "version": "1.1.0", "contract_version": "1.1.0", "algo_epoch": 100}, "110"),
        ({"ok": True, "version": "1.1.1", "contract_version": "1.1.0", "algo_epoch": 110, "min_plugin_version": "1.2.0"}, "1.2.0"),
    ]
    for payload, expected_token in bad_cases:
        ok, reason = check_predictor_compatibility(payload)
        assert ok is False, f"Expected incompatible for {payload}"
        assert expected_token in reason

    # 通过真实 HTTP health 检查验证 client 状态
    class _LegacyHealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            raw = json.dumps({"ok": True, "version": "1.1.0"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _LegacyHealthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cli = PredictorBridgeClient(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        health = cli.check_health(timeout_sec=2.0)
        assert health is not None
        assert cli.version_incompatible is True
        assert cli.last_error_category == "version_incompatible"
        cat, msg = cli.get_diagnostic_guidance()
        assert cat == "version_incompatible"
        assert PREDICTOR_RELEASES_URL in msg
        assert "contract_version" in msg
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# 7. 阶段窗口 30/20/15 秒与未知倒计时禁止墙钟降级
# ---------------------------------------------------------------------------


def test_v111_phase_windows_30_20_15_and_unknown_countdown_never_triggers_fallback(
    monkeypatch,
) -> None:
    assert PHASE_DURATION_DEFAULTS == {
        "CLUE_BUY": 30.0,
        "CLUE_AUCTION": 20.0,
        "FINAL_BID": 15.0,
    }

    app, _ctx, records = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )

    # 1) CLUE_AUCTION 窗口 20s：剩 12s (60%) 不告警，剩 10s (50%) 触发告警
    assert app._update_phase_timeout_tracker("CLUE_AUCTION", 2, 19, None) is False
    assert app._update_phase_timeout_tracker("CLUE_AUCTION", 2, 12, None) is False
    assert app._active_bridge_timeout_alert is None
    assert app._update_phase_timeout_tracker("CLUE_AUCTION", 2, 10, None) is True
    assert app._active_bridge_timeout_alert is not None
    assert app._active_bridge_timeout_alert["window_sec"] == 20.0
    assert app._active_bridge_timeout_alert["remaining_ratio"] == pytest.approx(0.5)

    # 2) FINAL_BID 倒计时未知（None）：即便墙钟已过去 25s >> 7.5s，也严禁伪造 50% 告警或触发交易降级！
    app._reset_match_state()
    records["warning"].clear()
    assert app._update_phase_timeout_tracker("FINAL_BID", 4, None, None) is False
    app._phase_started_ts -= 25.0
    assert app._update_phase_timeout_tracker("FINAL_BID", 4, None, None) is False
    assert app._phase_timeout_triggered is False
    assert app._active_bridge_timeout_alert is None
    assert records["warning"] == []

    # 3) final_bid_decision 在 countdown_sec=None 且预测器返回 provisional 时，不触发墙钟降级去按 ref_min 出价！
    clicks: list[Any] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(kws) or True
    obs_unknown_cd = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=None,
        ref_min=3_000_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=_valid_v110_decision(provisional=True),
    )
    app._observe_frame = lambda request_decision=False: obs_unknown_cd
    res = app.final_bid_decision()
    assert res.kind == "wait"
    assert clicks == []
    assert app._active_bridge_timeout_alert is None


# ---------------------------------------------------------------------------
# 8. v1.1.1 / versionCode 18 元数据一致性校验
# ---------------------------------------------------------------------------


def test_v111_manifest_and_version_sync() -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["id"] == "auction_afk"
    assert meta["name"] == "千王之王 · 拍卖大亨挂机助手"
    assert meta["cover"] == "cover.webp"
    assert meta["version"] == "1.1.1"
    assert meta["versionCode"] == 18
    assert const.APP_ID == "auction_afk"
    assert PLUGIN_VERSION == "1.1.1"

    pyproject = (PLUGIN_REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.1.1"' in pyproject
