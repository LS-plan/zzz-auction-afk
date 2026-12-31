"""v1.0.12 单元测试：原生收益战报推送、提前抢拍安全开关、首局冷启动预热与繁忙快速重试、非 16:9 一次性告警。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.state_parser import (  # noqa: E402
    CommandType,
    FrameObservation,
    SettlementSnapshot,
    ShopClueCard,
    _should_trigger_early_auction,
    plan_next_instruction,
)


def _install_od_stubs(monkeypatch, log_records: dict[str, list[str]] | None = None):
    """注入最小 one_dragon / zzz_od 桩模块，支持离线实例化 AuctionAfkConfig 与 AuctionAfkApp。"""
    records = log_records if log_records is not None else {"info": [], "warning": [], "error": []}

    class _Point:
        def __init__(self, x: int, y: int) -> None:
            self.x, self.y = x, y

    class _Res:
        def __init__(self, kind: str, status: str = "", wait: float = 0.0) -> None:
            self.kind = kind
            self.status = status
            self.wait = wait

    class _AppConfigBase:
        def __init__(self, app_id: str = "", instance_idx: int = 0, group_id: str = "") -> None:
            self._data: dict[str, Any] = {}

        def get(self, key: str, default: Any = None) -> Any:
            return self._data.get(key, default)

        def update(self, key: str, value: Any) -> None:
            self._data[key] = value

    class _BaseApp:
        def __init__(self, ctx, **_kw) -> None:
            self.ctx = ctx
            self.last_screenshot = None

        def round_wait(self, status: str = "", wait: float = 1.0):
            return _Res("wait", status, wait)

        def round_success(self, status: str = "", wait: float = 0.0):
            return _Res("success", status, wait)

        def round_fail(self, status: str = ""):
            return _Res("fail", status, 0.0)

        def round_retry(self, status: str = "", wait: float = 1.0):
            return _Res("retry", status, wait)

    def _identity_dec(*_a, **_kw):
        return lambda fn: fn

    def _node_notify(*_a, **kw):
        def _wrap(fn):
            fn._node_notify_kwargs = kw
            return fn

        return _wrap

    stub_mods: dict[str, types.ModuleType] = {}
    for mod_name in (
        "one_dragon",
        "one_dragon.base",
        "one_dragon.base.config",
        "one_dragon.base.config.config_item",
        "one_dragon.base.geometry",
        "one_dragon.base.geometry.point",
        "one_dragon.base.operation",
        "one_dragon.base.operation.application",
        "one_dragon.base.operation.application.application_config",
        "one_dragon.base.operation.operation_edge",
        "one_dragon.base.operation.operation_node",
        "one_dragon.base.operation.operation_notify",
        "one_dragon.base.operation.operation_round_result",
        "one_dragon.utils",
        "one_dragon.utils.log_utils",
        "zzz_od",
        "zzz_od.application",
        "zzz_od.application.zzz_application",
        "zzz_od.operation",
        "zzz_od.operation.back_to_normal_world",
    ):
        stub_mods[mod_name] = types.ModuleType(mod_name)

    stub_mods["one_dragon.base.config.config_item"].ConfigItem = (
        lambda label, val: SimpleNamespace(label=label, value=val)
    )
    stub_mods["one_dragon.base.geometry.point"].Point = _Point
    stub_mods["one_dragon.base.operation.application.application_config"].ApplicationConfig = _AppConfigBase
    stub_mods["one_dragon.base.operation.operation_edge"].node_from = _identity_dec
    stub_mods["one_dragon.base.operation.operation_node"].operation_node = _identity_dec
    stub_mods["one_dragon.base.operation.operation_notify"].NotifyTiming = SimpleNamespace(
        CURRENT_DONE="current_done"
    )
    stub_mods["one_dragon.base.operation.operation_notify"].node_notify = _node_notify
    stub_mods["one_dragon.base.operation.operation_round_result"].OperationRoundResult = _Res
    stub_mods["one_dragon.utils.log_utils"].log = SimpleNamespace(
        info=lambda msg, *a, **k: records["info"].append(str(msg)),
        warning=lambda msg, *a, **k: records["warning"].append(str(msg)),
        error=lambda msg, *a, **k: records["error"].append(str(msg)),
    )
    stub_mods["zzz_od.application.zzz_application"].ZApplication = _BaseApp
    stub_mods["zzz_od.operation.back_to_normal_world"].BackToNormalWorld = object

    for k, v in stub_mods.items():
        monkeypatch.setitem(sys.modules, k, v)
    sys.modules.pop("auction_afk.config", None)
    sys.modules.pop("auction_afk.input_helper", None)
    sys.modules.pop("auction_afk.app", None)

    from auction_afk.app import AuctionAfkApp
    from auction_afk.config import AuctionAfkConfig, ProfitNotifyModeEnum

    return AuctionAfkApp, AuctionAfkConfig, ProfitNotifyModeEnum, records


def _make_config(AuctionAfkConfig, **overrides):
    cfg = AuctionAfkConfig(instance_idx=0, group_id="default")
    cfg.enable_predictor_bridge = False
    cfg.enable_auto_start_predictor = False
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


# ---------------------------------------------------------------------------
# 1. Config defaults, enum values & version metadata
# ---------------------------------------------------------------------------


def test_v1012_version_and_config_defaults(monkeypatch) -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["version"] == "1.2.1"
    assert meta["versionCode"] == 21
    pyproject = (PLUGIN_REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.2.1"' in pyproject

    _, AuctionAfkConfig, ProfitNotifyModeEnum, _ = _install_od_stubs(monkeypatch)
    assert ProfitNotifyModeEnum.EVERY_5.value.value == 5
    assert ProfitNotifyModeEnum.EVERY_1.value.value == 1
    assert ProfitNotifyModeEnum.EVERY_10.value.value == 10
    assert ProfitNotifyModeEnum.FINISH_ONLY.value.value == 0
    assert ProfitNotifyModeEnum.OFF.value.value == -1

    cfg = AuctionAfkConfig(instance_idx=0, group_id="default")
    assert cfg.profit_notify_interval == 5
    assert cfg.enable_early_auction_rush is False

    cfg.profit_notify_interval = 10
    cfg.enable_early_auction_rush = True
    assert cfg.profit_notify_interval == 10
    assert cfg.enable_early_auction_rush is True

    flyout_src = (PLUGIN_REPO / "auction_afk" / "setting_flyout.py").read_text(encoding="utf-8")
    assert "ProfitNotifyModeEnum" in flyout_src
    assert '"profit_notify_interval"' in flyout_src
    assert '"enable_early_auction_rush"' in flyout_src
    assert "允许自动提前抢拍" in flyout_src


# ---------------------------------------------------------------------------
# 2. Native OneDragon Profit Notification (interval / finish / off / disabled / missing)
# ---------------------------------------------------------------------------


def test_v1012_profit_notify_interval_finish_and_coin_tracking(monkeypatch) -> None:
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    pushed: list[dict[str, Any]] = []

    class _FakePushService:
        push_config = SimpleNamespace(send_image=True)

        def push_async(self, *, title: str, content: str, image=None, channel_id=None) -> None:
            pushed.append({"title": title, "content": content, "image": image})

    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        notify_config=SimpleNamespace(enable_notify=True, title="一条龙通知"),
        push_service=_FakePushService(),
        ocr=SimpleNamespace(run_ocr=lambda _img: {}),
    )
    cfg = _make_config(AuctionAfkConfig, profit_notify_interval=2, target_matches=4)
    app = AuctionAfkApp(ctx, cfg)
    app._settlement_dwell_sec = 0.0
    app.last_screenshot = np.full((1080, 1920, 3), 90, dtype=np.uint8)
    app._click_ocr_or_area = lambda *a, **k: True

    # First lobby read locks session_start_coins; second updates session_latest_coins
    ctx.ocr.run_ocr = lambda _img: {"新贵场": None, "入场费": None, "推荐本金": None, "匹配": None, "4.45M / 50K": None}
    app._observe_frame()
    assert app.session_start_coins == 4_450_000
    assert app.session_latest_coins == 4_450_000

    # Match 1 settlement (interval=2 -> should NOT push yet; deferred until lobby balance confirm)
    st1 = SettlementSnapshot(won=True, dividend_triggered=False, actual_value=2_697_000, winner_cost=2_372_000, net_delta=325_000)
    real_observe = app._observe_frame
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st1)
    app.settlement_and_return()
    assert app.completed_matches == 1
    assert app.session_won_matches == 1
    assert app.session_net_delta == 325_000
    assert len(pushed) == 0

    # Return to lobby after Match 1 (+325,000 -> 4,775,000) and reset match state for Match 2
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"新贵场": None, "入场费": None, "推荐本金": None, "匹配": None, "4,775,000 / 50K": None}
    app._observe_frame()
    app._reset_match_state()
    assert len(pushed) == 0

    # Match 2 settlement (interval=2) -> returns to lobby (-153,000 -> 4,622,000) -> MUST push interval report with image
    st2 = SettlementSnapshot(won=False, dividend_triggered=True, actual_value=2_200_000, winner_cost=2_500_000, net_delta=-153_000)
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st2)
    app.settlement_and_return()
    assert app.completed_matches == 2
    assert app.session_won_matches == 1
    assert app.session_dividend_matches == 1
    assert app.session_net_delta == 172_000
    assert app.session_best_delta == 325_000
    assert app.session_worst_delta == -153_000
    assert len(pushed) == 0  # Two-phase accounting: waits for lobby balance confirmation before sending report

    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"新贵场": None, "入场费": None, "推荐本金": None, "匹配": None, "4,622,000 / 50K": None}
    app._observe_frame()
    assert len(pushed) == 1
    assert pushed[0]["title"] == "一条龙通知"
    assert pushed[0]["image"] is app.last_screenshot
    body = pushed[0]["content"]
    assert "【千王之王 · 收益战报】新贵场 · 预测器智能联动" in body
    assert "已完成：2 局（获拍 1 局 / 分红 1 局）" in body
    assert "本局实值：220.0万 | 本局盈亏：-15.3万" in body
    assert "累计净盈亏：+17.2万（最高 +32.5万 / 最低 -15.3万）" in body
    assert "4.45M → 4.62M" in body

    # finish_all pushes ONE finish notification and embeds compact summary in round_success status
    # (no @node_notify decorator to avoid duplicate end-of-task pushes)
    ctx.push_service.push_config.send_image = False
    res_fin = app.finish_all()
    assert len(pushed) == 2
    assert pushed[1]["image"] is None
    assert "已完成 2 局" in res_fin.status
    assert "净盈亏 +17.2万" in res_fin.status
    assert getattr(AuctionAfkApp.finish_all, "_node_notify_kwargs", None) is None


def test_v1012_profit_notify_off_disabled_and_missing_push_service(monkeypatch) -> None:
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    pushed: list[str] = []

    class _FakePushService:
        push_config = SimpleNamespace(send_image=False)

        def push_async(self, *, title: str, content: str, image=None, channel_id=None) -> None:
            pushed.append(content)

    # 1. OFF (-1): never pushes on interval or finish
    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        notify_config=SimpleNamespace(enable_notify=True, title="通知"),
        push_service=_FakePushService(),
    )
    app_off = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig, profit_notify_interval=-1))
    app_off.completed_matches = 5
    assert app_off._push_profit_notify(trigger="interval") is False
    assert app_off._push_profit_notify(trigger="finish") is False
    assert pushed == []

    # 2. FINISH_ONLY (0): skips interval, pushes on finish
    app_fin = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig, profit_notify_interval=0))
    app_fin.completed_matches = 5
    assert app_fin._push_profit_notify(trigger="interval") is False
    assert app_fin._push_profit_notify(trigger="finish") is True
    assert len(pushed) == 1

    # 3. notify_config.enable_notify=False: silently skips
    ctx_disabled = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        notify_config=SimpleNamespace(enable_notify=False, title="通知"),
        push_service=_FakePushService(),
    )
    app_dis = AuctionAfkApp(ctx_disabled, _make_config(AuctionAfkConfig, profit_notify_interval=1))
    app_dis.completed_matches = 1
    assert app_dis._push_profit_notify(trigger="interval") is False
    assert app_dis._push_profit_notify(trigger="finish") is False
    assert len(pushed) == 1

    # 4. Missing push_service / notify_config (test stub): silently no-ops, zero exceptions
    ctx_stub = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app_stub = AuctionAfkApp(ctx_stub, _make_config(AuctionAfkConfig, profit_notify_interval=1))
    app_stub.completed_matches = 1
    assert app_stub._push_profit_notify(trigger="interval") is False
    assert app_stub._push_profit_notify(trigger="finish") is False

    # 5. push_async raises exception: caught cleanly, zero crash
    class _BrokenPush:
        push_config = SimpleNamespace(send_image=False)

        def push_async(self, **_kw) -> None:
            raise RuntimeError("channel failed")

    ctx_err = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        notify_config=SimpleNamespace(enable_notify=True, title="通知"),
        push_service=_BrokenPush(),
    )
    app_err = AuctionAfkApp(ctx_err, _make_config(AuctionAfkConfig, profit_notify_interval=1))
    app_err.completed_matches = 1
    assert app_err._push_profit_notify(trigger="finish") is False


# ---------------------------------------------------------------------------
# 3. enable_early_auction_rush toggle in state_parser
# ---------------------------------------------------------------------------


def test_v1012_early_auction_rush_toggle_respected() -> None:
    dec_rush = {
        "ready": True,
        "committed": True,
        "clue_buy": {"action": "skip", "reason": "不买"},
        "clue_auction": {"action": "skip", "reason": "不抢"},
        "early_auction": {"action": "rush", "rush_cost": 50_000, "reason": "提前抢拍"},
    }
    obs_buy = FrameObservation(
        phase="CLUE_BUY",
        round_num=2,
        countdown_sec=12,
        bought_clue_this_round=True,
        continue_btn_enabled=True,
        predictor_decision=dec_rush,
    )
    assert _should_trigger_early_auction(obs_buy, "predictor_smart_play") == (False, "")
    assert _should_trigger_early_auction(
        obs_buy, "predictor_smart_play", enable_early_auction_rush=False
    ) == (False, "")
    assert _should_trigger_early_auction(
        obs_buy, "predictor_smart_play", enable_early_auction_rush=True
    )[0] is True

    # Disabled (default): CLUE_BUY falls through to SKIP_CLUE_STAGE, CLUE_AUCTION/CLUE_WAIT return WAIT
    for obs_case, expected_cmd in (
        (obs_buy, CommandType.SKIP_CLUE_STAGE),
        (
            FrameObservation(
                phase="CLUE_AUCTION",
                round_num=2,
                countdown_sec=10,
                shop_clues=(ShopClueCard(slot=1, text="线索1", cost=3_000, is_leading=True),),
                predictor_decision=dec_rush,
            ),
            CommandType.WAIT,
        ),
        (
            FrameObservation(
                phase="CLUE_WAIT",
                round_num=2,
                countdown_sec=10,
                predictor_decision=dec_rush,
            ),
            CommandType.WAIT,
        ),
    ):
        inst_off = plan_next_instruction(
            obs=obs_case,
            strategy="predictor_smart_play",
            arena_key="upstart",
            base_cap=0,
            preferred_agent="yeshunguang",
            enable_asset_guard=True,
            enable_ref_floor_boost=True,
            match_wait_seconds=5.0,
            enable_early_auction_rush=False,
        )
        assert inst_off.command == expected_cmd

        inst_on = plan_next_instruction(
            obs=obs_case,
            strategy="predictor_smart_play",
            arena_key="upstart",
            base_cap=0,
            preferred_agent="yeshunguang",
            enable_asset_guard=True,
            enable_ref_floor_boost=True,
            match_wait_seconds=5.0,
            enable_early_auction_rush=True,
        )
        assert inst_on.command == CommandType.TRIGGER_EARLY_AUCTION


# ---------------------------------------------------------------------------
# 4. Cold-start warmup & busy=True / not_ready fast retry (~0.35s)
# ---------------------------------------------------------------------------


def test_v1012_first_match_warmup_and_busy_fast_retry(monkeypatch) -> None:
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    cfg = _make_config(AuctionAfkConfig, enable_predictor_bridge=True, strategy="predictor_smart_play")
    app = AuctionAfkApp(ctx, cfg)
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)

    warmups: list[dict[str, Any]] = []
    app._bridge.warmup = lambda payload, screen_rgb=None: warmups.append(payload)

    # First entry into R1 CLUE_BUY via wait_match_and_ready sends warmup exactly once
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="CLUE_BUY", round_num=1)
    r_enter = app.wait_match_and_ready()
    assert r_enter.kind == "success" and r_enter.status == "进入线索购买"
    assert len(warmups) == 1
    assert warmups[0]["phase"] == "CLUE_BUY"

    # Calling again does NOT spam warmup
    app._warmup_bridge_before_first_match(phase="MATCH_POPUP")
    assert len(warmups) == 1

    # CLUE_BUY with busy=True (even at countdown_sec=3!) -> fast retry 0.35s instead of skipping clue
    app._bridge.last_busy = True
    app._bridge.last_status = "busy"
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="CLUE_BUY",
        round_num=1,
        countdown_sec=3,
        continue_btn_enabled=True,
        predictor_decision=None,
    )
    r_buy_busy = app.clue_buy_decision()
    assert r_buy_busy.kind == "wait"
    assert r_buy_busy.wait == pytest.approx(0.35)
    assert "重试" in r_buy_busy.status

    # CLUE_AUCTION with not_ready -> fast retry 0.35s
    app._bridge.last_busy = False
    app._bridge.last_status = "not_ready"
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="CLUE_AUCTION",
        round_num=1,
        countdown_sec=6,
        predictor_decision={"ready": False},
    )
    r_auc_retry = app.clue_auction_decision()
    assert r_auc_retry.kind == "wait"
    assert r_auc_retry.wait == pytest.approx(0.35)
    assert "重试" in r_auc_retry.status


# ---------------------------------------------------------------------------
# 5. Non-16:9 one-shot resolution warning
# ---------------------------------------------------------------------------


def test_v1012_non_16_9_resolution_warns_once_and_16_9_is_silent(monkeypatch) -> None:
    records: dict[str, list[str]] = {"info": [], "warning": [], "error": []}
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch, log_records=records)
    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))

    # 2560x1600 (16:10) -> warns exactly once
    app_wide = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig))
    app_wide.last_screenshot = np.full((1600, 2560, 3), 64, dtype=np.uint8)
    app_wide._check_resolution_once()
    app_wide._check_resolution_once()
    app_wide._check_resolution_once()
    res_warns = [w for w in records["warning"] if "非 16:9" in w]
    assert len(res_warns) == 1
    assert "2560x1600" in res_warns[0]
    assert "1920×1080" in res_warns[0]

    # 1920x1080 (16:9) -> zero warnings
    records["warning"].clear()
    app_std = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig))
    app_std.last_screenshot = np.full((1080, 1920, 3), 64, dtype=np.uint8)
    app_std._check_resolution_once()
    assert records["warning"] == []
